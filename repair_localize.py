"""Locate issue-related Python source and tests in the current worktree, without importing it."""

import ast
from collections import Counter
from dataclasses import dataclass
import keyword
import math
import os
from pathlib import Path
import re

from repair_snapshot import PRIVATE_META


IDENT = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
PARTS = re.compile(r"_+|(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
HAN = re.compile(r"[\u3400-\u9fff]{2,}")
DEFINITION = re.compile(r"^[ \t]*(?:async\s+def|def|class)\s+([A-Za-z_]\w*)", re.M)
CALL = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
FILE_REF = re.compile(
    r"""(?:File\s+["']([^"'\n]+\.py)["']|([\w./\\-]+\.py)\b)(?:(?::|,\s*line\s+)(\d{1,8}))?""",
    re.I,
)
STOP = set(keyword.kwlist) | set(
    "the and for with from this that are was have has when should does would could "
    "will only after before into using use not file line error traceback python tests "
    "test issue code expected actual example instead return true false none bug fix".split()
)


def _word_counts(text):
    words = Counter()
    for name, frequency in Counter(IDENT.findall(text)).items():
        variants = {name.lower()}
        if "_" in name or not name.islower():
            variants.update(part.lower() for part in PARTS.split(name))
        for word in variants:
            if len(word) >= 3 and word not in STOP:
                words[word] += frequency
    for chunk in HAN.findall(text):
        words.update(chunk[i:i + 2] for i in range(len(chunk) - 1))
    return words


def terms(text):
    return set(_word_counts(text))


@dataclass
class Location:
    path: str
    symbol: str
    line: int
    reason: str
    snippet: str
    is_test: bool

    def label(self):
        return f"{self.path}:{self.line} · {self.symbol[:160]} · {self.reason[:200]}"


@dataclass
class _Document:
    path: str
    is_test: bool
    counts: dict
    length: int
    named: set
    path_hits: set
    anchor: int | None
    calls: set


def _definitions(body, parent=""):
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = f"{parent}.{node.name}" if parent else node.name
            start = min([node.lineno] + [d.lineno for d in node.decorator_list])
            end = node.end_lineno
            if isinstance(node, ast.ClassDef):
                # Score a class by its own header/fields, rather than text from every method.
                child_starts = [child.lineno for child in node.body
                                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
                if child_starts:
                    end = min(child_starts) - 1
            yield name, start, end
            yield from _definitions(node.body, name)


def _syntax_tree(text):
    if len(text) <= 256_000:
        try:
            return ast.parse(text)
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            pass
    return None


def _failing_test_calls(text, line, named_tests, file_calls):
    """Use just the implicated test when a module exercises multiple features."""
    tree = _syntax_tree(text)
    if tree is None:
        return file_calls
    tests = [node for node in ast.walk(tree)
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test")]
    selected = [test for test in tests if line and test.lineno <= line <= test.end_lineno]
    if not selected:
        selected = [test for test in tests if test.name.lower() in named_tests]
    if not selected:
        return file_calls if line is not None else set()
    calls = set()
    for test in selected:
        for node in ast.walk(test):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    calls.add(node.func.id.lower())
                elif isinstance(node.func, ast.Attribute):
                    calls.add(node.func.attr.lower())
    return calls


def _best_excerpt(text, weights, line, linked, is_test):
    lines = text.splitlines() or [""]
    anchor = line if line and 1 <= line <= len(lines) else 0
    query = weights.keys()
    def score(words):
        return sum(weights[word] for word in sorted(words & query))

    tree = _syntax_tree(text)
    spans = list(_definitions(tree.body)) if tree is not None else []
    def rank(span):
        name, start, end = span
        exact = terms(name.rsplit(".", 1)[-1])
        inside = bool(anchor and start <= anchor <= end)
        body = terms("\n".join(lines[start - 1:end]))
        return (inside, score(exact) * 5 + score(terms(name)) + score(body) +
                (6 if exact & linked else 0) + 2 * len(body & linked), start - end, -start)

    candidates = [(rank(span), span) for span in spans]
    if anchor:
        candidates = [item for item in candidates if item[0][0]]
        # A traceback identifies the innermost definition containing that line.
        candidates.sort(key=lambda item: item[0][2:], reverse=True)
    else:
        candidates = sorted((item for item in candidates if item[0][1] > 0),
                            key=lambda item: item[0], reverse=True)
    name, start, end = candidates[0][1] if candidates else ("<module>", 1, len(lines))
    if anchor:
        focus = anchor
    elif name != "<module>" and (terms(name) & (query | linked)):
        focus = start
    else:
        def line_score(i):
            words = terms(lines[i - 1])
            return score(words) + 2 * len(words & linked)
        focus = max(range(start, end + 1), key=line_score)
    first = max(start, focus - 8)
    last = min(end, first + 49)
    if len(lines) <= 50 and len(text) <= 2800:
        first, last = 1, len(lines)
        if is_test and candidates and not anchor:
            # Related tests can call the same API. Show equally supported names with the small module.
            tied = [span[0] for key, span in candidates if key[1] == candidates[0][0][1]]
            name = " / ".join(tied[:3])
    # Bound every line so one generated line cannot consume all later evidence.
    snippet = "\n".join(f"{i}: {lines[i - 1][:300]}" for i in range(first, last + 1))[:3200]
    return name, focus, snippet


def python_files(workspace):
    for parent, dirs, files in os.walk(workspace):
        dirs[:] = sorted(d for d in dirs if d.lower() not in PRIVATE_META
                         and not Path(parent, d).is_symlink())
        for filename in sorted(f for f in files if f.endswith(".py")):
            path = Path(parent, filename)
            if not path.is_symlink() and path.is_file():
                yield path.relative_to(workspace).as_posix(), path


def is_test_path(path):
    path = Path(path)
    return (path.name.startswith("test_") or path.name.endswith("_test.py")
            or path.stem == "tests" or bool({"test", "tests"}.intersection(path.parts[:-1])))


def locate(workspace, issue, feedback=None, *, sources=None):
    """Return up to five distinct source files and two tests; an empty list means no lexical lead."""
    workspace = Path(workspace)
    feedback = feedback or {}
    description = "\n".join((issue, feedback.get("text", ""), feedback.get("comment", "")))
    anchors = {}
    for match in FILE_REF.finditer(description):
        path = (match[1] or match[2]).replace("\\", "/").removeprefix("./")
        anchors[path] = int(match[3] or 0) or anchors.get(path, 0)
    if feedback.get("file"):
        # A deleted/old-side line number may no longer address the starting worktree.
        anchors[feedback["file"]] = feedback.get("line", 0) if feedback.get("side") == "new" else 0
    query = terms(description)
    documents = []
    frequencies = Counter()
    test_calls = set()
    archive = sources.items() if sources is not None else (
        (path, file.read_text(encoding="utf-8-sig", errors="replace"))
        for path, file in python_files(workspace)
    )
    for path, text in archive:
        words = _word_counts(text)
        hits = {word: words[word] for word in query.intersection(words)}
        named = {s.lower() for s in DEFINITION.findall(text)}
        path_hits = query & terms(Path(path).with_suffix("").as_posix())
        frequencies.update(hits.keys() | path_hits)
        matched = next((line for key, line in reversed(anchors.items())
                        if key == path or key.endswith("/" + path)
                        or path.endswith("/" + key)), None)
        is_test = is_test_path(path)
        calls = {s.lower() for s in CALL.findall(text)} if is_test else set()
        named_tests = {name for name in named & query if name.startswith("test")} if is_test else set()
        if is_test and (matched is not None or named_tests):
            test_calls.update(_failing_test_calls(text, matched, named_tests, calls) - STOP)
        documents.append(_Document(path, is_test, hits, sum(words.values()),
                                   named, path_hits, matched, calls))

    weights = {s: math.log1p((len(documents) - count + 0.5) / (count + 0.5))
               for s, count in frequencies.items()}
    avg_length = max(1, sum(doc.length for doc in documents) / max(1, len(documents)))
    def select(want_tests, links, limit):
        ranked = []
        for doc in documents:
            if doc.is_test != want_tests:
                continue
            symbols = doc.named & query
            related = (doc.calls if doc.is_test else doc.named) & links
            if doc.anchor is None and not (doc.counts or doc.path_hits or related):
                continue
            # BM25 (k1=1.2, b=.75) on source; exact definitions and path components add separate signals.
            norm = 1.2 * (0.25 + 0.75 * doc.length / avg_length)
            strength = sum(weights[w] * 2.2 * tf / (tf + norm) for w, tf in sorted(doc.counts.items()))
            strength += sum(4 * weights.get(w, 0) for w in sorted(symbols))
            strength += sum(2 * weights[w] for w in sorted(doc.path_hits))
            strength += 4 * min(2, len(related))
            ranked.append((doc, strength, symbols, related))
        ranked.sort(key=lambda row: (row[0].anchor is None, not row[0].anchor, -row[1], row[0].path))
        result = []
        for doc, _, symbols, related in ranked[:limit]:
            text = sources[doc.path] if sources is not None else (
                workspace / doc.path
            ).read_text(encoding="utf-8-sig", errors="replace")
            name, focus, snippet = _best_excerpt(text, weights, doc.anchor, related, doc.is_test)
            reasons = []
            if doc.anchor is not None:
                reasons.append("指向该文件的堆栈或路径")
            if symbols:
                reasons.append("符号 " + ", ".join(sorted(symbols)[:3]))
            if related:
                reasons.append("测试引用 " + ", ".join(sorted(related)[:3]))
            if not reasons:
                words = sorted(doc.counts.keys() | doc.path_hits, key=lambda w: (-weights.get(w, 0), w))
                reasons.append("命中 " + ", ".join(words[:3]))
            result.append(Location(doc.path, name, focus, "，".join(reasons), snippet, doc.is_test))
        return result

    implementations = select(False, test_calls, 5)
    names = {item.symbol.rsplit(".", 1)[-1].lower() for item in implementations if item.symbol != "<module>"}
    return implementations + select(True, names, 2)
