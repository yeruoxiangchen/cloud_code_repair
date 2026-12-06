"""One-hop Python localization from the current source snapshot."""

import ast
from collections import OrderedDict, defaultdict
from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import os
from pathlib import PurePosixPath
import stat

from repair_context import workspace_path
from repair_localize import FILE_REF, Location, _syntax_tree, is_test_path, locate, python_files
from repair_snapshot import PRIVATE_META


DEFINITION = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
MAX_INSPECT_FILE = 512 * 1024


def dotted(node):
    parts = []
    while isinstance(node, ast.Attribute) and len(parts) < 12:
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        return (node.id, *reversed(parts))
    return ()


def module_name(path):
    parts = PurePosixPath(path).with_suffix("").parts
    if parts[0] == "src" and len(parts) > 1:
        parts = parts[1:]
    return parts[:-1] if parts[-1] == "__init__" else parts


def imports(nodes, package):
    bindings = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            for item in node.names:
                path = tuple(item.name.split("."))
                bindings[item.asname or path[0]] = path if item.asname else path[:1]
        elif isinstance(node, ast.ImportFrom) and node.level <= len(package):
            root = package[:len(package) - node.level + 1] if node.level else ()
            module = root + (tuple(node.module.split(".")) if node.module else ())
            for item in node.names:
                if item.name != "*":
                    bindings[item.asname or item.name] = (*module, item.name)
    return bindings


def body_nodes(body):
    """Walk the current scope without attributing nested function calls to it."""
    pending = list(reversed(body))
    while pending:
        node = pending.pop()
        if not isinstance(node, (*DEFINITION, ast.Lambda)):
            yield node
            pending.extend(reversed(list(ast.iter_child_nodes(node))))


@dataclass(frozen=True)
class Symbol:
    path: str
    name: str
    start: int
    definition: int
    end: int
    header_end: int
    calls: tuple
    bindings: dict


def definitions(path, body, package, parent=""):
    for node in body:
        if not isinstance(node, DEFINITION):
            continue
        name = f"{parent}.{node.name}" if parent else node.name
        start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
        inside = list(body_nodes(node.body)) if not isinstance(node, ast.ClassDef) else []
        calls = tuple((item.lineno, dotted(item.func)) for item in inside if isinstance(item, ast.Call))[:64]
        local = imports(inside, package)
        # An argument or local assignment can shadow a module-level alias.
        for item in inside:
            if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store):
                local[item.id] = ()
        if not isinstance(node, ast.ClassDef):
            for arg in ast.walk(node.args):
                if isinstance(arg, ast.arg):
                    local[arg.arg] = ()
        yield Symbol(path, name, start, node.lineno, node.end_lineno,
                     max(node.lineno, node.body[0].lineno - 1), calls, local)
        yield from definitions(path, node.body, package, name)


class SymbolCache:
    def __init__(self, limit=2048):
        self.files = OrderedDict()
        self.limit = limit

    def parse(self, path, text, scope):
        key = (scope, path, hashlib.sha256(text.encode()).digest())
        if key in self.files:
            self.files.move_to_end(key)
            return self.files[key], True
        module = module_name(path)
        package = module if path.endswith("/__init__.py") else module[:-1]
        tree = _syntax_tree(text)
        if tree is None:
            value = ({}, ())
        else:
            try:
                value = (imports(tree.body, package), tuple(definitions(path, tree.body, package)))
            except RecursionError:
                value = ({}, ())
        self.files[key] = value
        if len(self.files) > self.limit:
            self.files.popitem(last=False)
        return value, False


class SymbolIndex:
    def __init__(self, workspace, cache, scope=""):
        self.workspace = workspace
        self.cache, self.scope = cache, scope
        self.sources = {}
        self.imports = {}
        self.by_file = {}
        self.modules = defaultdict(list)
        self.cache_hits = 0
        for path, file in python_files(workspace):
            self.update(path, file.read_text(encoding="utf-8-sig", errors="replace"))

    def update(self, path, text):
        if self.sources.get(path) == text:
            return
        module = module_name(path)
        if path in self.by_file:
            self.by_file.pop(path)
            self.imports.pop(path)
            self.modules[module].remove(path)
        if text is None:
            self.sources.pop(path, None)
            return
        self.sources[path] = text
        (bindings, symbols), reused = self.cache.parse(path, text, self.scope)
        self.cache_hits += reused
        if symbols:
            groups = defaultdict(list)
            for symbol in symbols:
                groups[symbol.name].append(symbol)
            self.by_file[path] = {name: values[0] for name, values in groups.items() if len(values) == 1}
            self.modules[module].append(path)
            self.imports[path] = bindings

    def symbol_at(self, location):
        symbols = self.by_file.get(location.path, {})
        if exact := symbols.get(location.symbol):
            return exact
        return min((s for s in symbols.values() if s.start <= location.line <= s.end),
                   key=lambda s: s.end - s.start, default=None)

    def resolve(self, source, parts):
        if not parts:
            return None
        head = parts[0]
        symbols = self.by_file[source.path]
        scope, _, _ = source.name.rpartition(".")
        if head in {"self", "cls"} and scope and len(parts) == 2:
            return symbols.get(f"{scope}.{parts[1]}")
        if head not in source.bindings and (target := symbols.get(".".join(parts))):
            return target
        binding = source.bindings.get(head, self.imports[source.path].get(head, ()))
        if not binding:
            return None
        qualified = binding + parts[1:]
        for split in range(len(qualified) - 1, 0, -1):
            paths = self.modules.get(qualified[:split], ())
            if len(paths) == 1:
                return self.by_file[paths[0]].get(".".join(qualified[split:]))
            if paths:
                break
        return None

    def location(self, symbol, reason, focus=None):
        focus = focus or symbol.definition
        first = symbol.start if symbol.end - symbol.start < 70 else max(symbol.start, focus - 12)
        last = min(first + 69, symbol.end)
        lines = self.sources[symbol.path].splitlines()
        header = lines[symbol.start - 1:symbol.header_end]
        excerpt = [f"{n}: {lines[n - 1][:320]}" for n in range(first, last + 1)]
        if first > symbol.header_end:
            excerpt = [*header[:8], "…", *excerpt]
        return Location(symbol.path, symbol.name, focus, reason, "\n".join(excerpt)[:4400],
                        is_test_path(symbol.path))

    def signature(self, location):
        symbol = self.symbol_at(location)
        if symbol is None:
            return location.label()
        lines = self.sources[symbol.path].splitlines()
        declared = "\n".join(lines[symbol.definition - 1:min(symbol.header_end, symbol.definition + 7)])[:480]
        module = ".".join(module_name(symbol.path))
        return f"Module in this layout: {module}\n{declared}" if module else declared

    def call_line(self, caller, target):
        name = target.name.rsplit(".", 1)[-1]
        return next((line for line, parts in caller.calls if parts and parts[-1] == name
                     and self.resolve(caller, parts) is target), None)

    def callers(self, target, *, other_files=False, tests=None):
        for path, symbols in self.by_file.items():
            if (other_files and path == target.path) or (tests is not None and is_test_path(path) != tests):
                continue
            for caller in symbols.values():
                if caller is not target and (line := self.call_line(caller, target)) is not None:
                    yield caller, line

    def refresh(self, path):
        """Read only a regular Python file beneath the live checkout, without following links."""
        relative = PurePosixPath(path)
        if (relative.is_absolute() or relative.suffix != ".py" or ".." in relative.parts
                or any(part.lower() in PRIVATE_META for part in relative.parts)
                or any(char in path for char in "\0\n\r<>")):
            return False
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        text = None
        try:
            with ExitStack() as stack:
                directory = os.open(self.workspace, directory_flags)
                stack.callback(os.close, directory)
                for part in relative.parts[:-1]:
                    directory = os.open(part, directory_flags, dir_fd=directory)
                    stack.callback(os.close, directory)
                fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(fd, "rb") as file:
                    info = os.fstat(file.fileno())
                    if stat.S_ISREG(info.st_mode) and info.st_size <= MAX_INSPECT_FILE:
                        data = file.read(MAX_INSPECT_FILE + 1)
                        if len(data) <= MAX_INSPECT_FILE:
                            text = data.decode("utf-8-sig", errors="replace")
        except OSError:
            pass
        self.update(relative.as_posix(), text)
        return text is not None

    def linked_caller(self, target, *, tests):
        # Refresh only shortlisted files and check the edge again against live code.
        candidates = []
        for caller, _ in self.callers(target, tests=tests):
            candidates.append(caller)
            if len(candidates) == 3:
                break
        for candidate in candidates:
            if candidate.path != target.path and not self.refresh(candidate.path):
                continue
            caller = self.by_file.get(candidate.path, {}).get(candidate.name)
            if caller and (line := self.call_line(caller, target)) is not None:
                return caller, line
        return None

    def inspect(self, target):
        if not isinstance(target, str) or not 0 < len(target) <= 320:
            raise ValueError("Provide a Python symbol, path.py:line, or path.py::symbol.")
        target = target.strip()
        path, separator, selector = target.partition("::")
        if not separator:
            path, separator, selector = target.partition(":")
        if separator:
            path = PurePosixPath(workspace_path(path)).as_posix()
            if not self.refresh(path):
                return {"output": "Source unavailable for inspection. Use read on a workspace file.", "sections": 0}
        else:
            matches = [(path, name) for path, symbols in self.by_file.items() for name in symbols
                       if name == target or name.rsplit(".", 1)[-1] == target]
            if len(matches) != 1:
                nearby = "\n".join(f"{p}::{name}" for p, name in matches[:6])
                return {"output": "Specify path.py::symbol or path.py:line."
                        + ("\n" + nearby if nearby else " Use grep to locate the definition."), "sections": 0}
            path, selector = matches[0]
            self.refresh(path)
        symbols = self.by_file.get(path, {})
        line = int(selector) if selector.isascii() and selector.isdecimal() else None
        anchor = (self.symbol_at(Location(path, "", line, "", "", False)) if line is not None
                  else symbols.get(selector))
        if anchor is None:
            return {"output": "No matching Python definition. Use read with a focused line range.", "sections": 0}

        body = [self.inspect_section("Target", anchor, line or anchor.definition, 44, 3900)]
        link = self.linked_caller(anchor, tests=False)
        if link:
            body.append(self.inspect_section("Caller", *link, 22, 1900))
        else:
            for _, parts in anchor.calls:
                callee = self.resolve(anchor, parts)
                if callee and callee is not anchor and not is_test_path(callee.path):
                    if callee.path != anchor.path:
                        self.refresh(callee.path)
                        callee = self.resolve(anchor, parts)
                    if callee:
                        body.append(self.inspect_section("Called implementation", callee, callee.definition, 22, 1900))
                        break
        check = self.linked_caller(anchor, tests=True)
        if check is None and link:
            check = self.linked_caller(link[0], tests=True)
        if check:
            body.append(self.inspect_section("Related test", *check, 24, 2100))
        return {"output": "\n\n".join(body), "sections": len(body)}

    def inspect_section(self, role, symbol, focus, limit, budget):
        first = max(symbol.start, focus - (limit // 3))
        lines = self.sources[symbol.path].splitlines()
        last = min(symbol.end, first + limit - 1)
        numbered = []
        for line in range(first, last + 1):
            excerpt = lines[line - 1]
            if len(excerpt) > 320:
                excerpt = excerpt[:320] + " … [line shortened]"
            numbered.append(f"{line}: {excerpt}")
        size = sum(len(row.encode()) + 1 for row in numbered)
        while size > budget and first < last:
            # Keep the requested line visible even in a span of very long lines.
            if focus - first > last - focus:
                size -= len(numbered.pop(0).encode()) + 1
                first += 1
            else:
                size -= len(numbered.pop().encode()) + 1
                last -= 1
        offsets = [f"offset={added}" for added in (symbol.start if first > symbol.start else None,
                                                   last + 1 if last < symbol.end else None) if added is not None]
        hint = "Read with " + " or ".join(offsets) + " for more of this definition." if offsets else ""
        return "\n".join([f"{role} · {symbol.name} at line {focus}", f"<path>/work/{symbol.path}</path>",
                          "<type>file</type>", "<content>", *numbered, "</content>", *([hint] if hint else [])])

    def rank(self, issue, feedback=None, failure=""):
        frames = [m for m in FILE_REF.finditer(failure)
                  if m.group(3) and not (m[1] or m[2]).startswith(("/checks/", "/tools/"))][-8:]
        lexical = locate(self.workspace, "\n".join((issue, *(frame.group(0) for frame in frames))),
                         feedback, sources=self.sources)
        if not lexical:
            return []
        def priority(item):
            for distance, frame in enumerate(reversed(frames)):
                path = (frame[1] or frame[2]).replace("\\", "/")
                if path == item.path or path.endswith("/" + item.path):
                    return (item.path != (feedback or {}).get("file"), distance)
            return (item.path != (feedback or {}).get("file"), len(frames)
                    + int(not item.reason.startswith("指向该文件")))

        seeds = sorted(lexical, key=priority)
        links = []
        for seed in seeds[:4]:
            symbol = self.symbol_at(seed)
            if symbol is None:
                continue
            for _, parts in sorted(symbol.calls, key=lambda call: abs(call[0] - seed.line)):
                target = self.resolve(symbol, parts)
                if target is not None and (target.path, target.name) != (symbol.path, symbol.name):
                    links.append(self.location(target, f"{seed.path}:{seed.line} 的 {symbol.name} 调用"))
                    if len(links) >= 8:
                        break
            if len(links) >= 8:
                break
        if feedback and (reviewed := self.symbol_at(seeds[0])) is not None:
            callers = []
            for caller, line in self.callers(reviewed, other_files=True):
                callers.append(self.location(caller, f"调用已评审的 {reviewed.name}", line))
                if len(callers) >= 2:
                    break
            links = [*callers, *links]
        ranked = []
        seen, source_counts = set(), defaultdict(int)
        files = {True: set(), False: set()}
        lexical_files = {item.path for item in seeds if not item.is_test}
        anchored = any(item.reason.startswith("指向该文件") for item in seeds)
        for item in [*seeds[:2], *links, *seeds[2:]]:
            key = (item.path, item.symbol)
            if key in seen or source_counts[item.path] >= 2:
                continue
            group = files[item.is_test]
            if (not anchored and not item.is_test and item.path not in lexical_files
                    and len(group | lexical_files) >= 5 and item.path not in group):
                # A setup call can mention unrelated helpers. Reserve the lexical files
                # unless the new link is rooted in a file/line or traceback.
                continue
            if item.path not in group and len(group) >= (2 if item.is_test else 5):
                continue
            seen.add(key)
            source_counts[item.path] += 1
            group.add(item.path)
            symbol = self.symbol_at(item)
            ranked.append(self.location(symbol, item.reason, item.line) if symbol else item)
        return ranked
