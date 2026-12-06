"""Budget source evidence and shorten stale tool observations before inference."""

import json
import posixpath
import re


CONTEXT_POLICIES = {"baseline", "symbols", "review", "full"}
READ_POLICIES = {"auto", "legacy", "bounded", "related"}
SOURCE_BUDGET = {"reproduction": 3200, "repair": 2000}
SOURCE_TOOLS = {"read", "inspect_code"}
SEARCH_TOOLS = SOURCE_TOOLS | {"glob", "grep", "list"}
WRITE_TOOLS = {"edit", "write", "apply_patch", "bash"}
PATCH_PATH = re.compile(r"(?m)^\*\*\* (?:Update File|Add File|Delete File|Move to): ([^\n]+)")
SOURCE_BLOCK = re.compile(r"<path>([^\n<>]+)</path>\n<type>file</type>\n<content>\n(.*?)\n</content>", re.S)
SOURCE_LINE = re.compile(r"[1-9][0-9]*: .*")


def failure_excerpt(log, limit=1800):
    lines = log.splitlines()
    signals = [line[:360] for line in lines if re.search(
        r'File .*line \d|^\s*E\s|AssertionError|^(?:FAIL|ERROR|FAILED|Traceback)\b', line)]
    if not signals:
        return log[-limit:]
    return "\n".join(signals[-8:])[-limit:]


async def pack(sections, tokenizer, budget):
    """Keep complete sections in priority order under the source evidence budget."""
    sections = [section for section in sections if section]

    async def choose(count):
        low, high = 0, len(sections)
        cost = 0
        while low < high:
            middle = (low + high + 1) // 2
            size = await count("\n\n".join(sections[:middle]))
            if size <= budget:
                low, cost = middle, size
            else:
                high = middle - 1
        return "\n\n".join(sections[:low]), low, cost

    if tokenizer:
        try:
            text, selected, tokens = await choose(tokenizer)
            return text, {"sections": selected, "tokens": tokens, "tokenizer": "llama.cpp", "budget": budget}
        except (OSError, ValueError, TimeoutError):
            pass

    async def byte_cost(text):
        return len(text.encode())

    text, selected, size = await choose(byte_cost)
    return text, {"sections": selected, "bytes": size, "tokenizer": "byte_fallback", "budget": budget}


def evidence_sections(index, locations, stage, *, revision="", failure=""):
    sections = [revision, "Most recent failed test:\n" + failure_excerpt(failure) if failure else ""]
    if stage == "reproduction":
        sections += [f"{item.label()}\n{index.signature(item)}" for item in locations if not item.is_test]
        locations = sorted(locations, key=lambda item: not item.is_test)
    else:
        # Reserve a quick navigation map before opening the larger function bodies.
        sections.append("\n".join(item.label() for item in locations))
    sections.extend(f"{item.label()}\n{item.snippet}" for item in locations)
    return sections


def workspace_path(path):
    if not isinstance(path, str):
        return None
    # Keep traversal components for the inspection endpoint to reject.
    return path.removeprefix("/work/").removeprefix("/testbed/").removeprefix("./")


def tool_arguments(call):
    function = call.get("function") or {}
    if not isinstance(function, dict):
        return None, {}
    raw = function.get("arguments")
    try:
        args = json.loads(raw) if isinstance(raw, str) else {}
    except ValueError:
        args = {}
    name = function.get("name")
    return name if isinstance(name, str) else None, args if isinstance(args, dict) else {}


def summarize_test(text):
    try:
        result = json.loads(text)
    except ValueError:
        return None
    if not isinstance(result, dict) or "exit" not in result or not isinstance(result.get("log"), str):
        return None
    return json.dumps({**result, "log": failure_excerpt(result["log"], 1000)}, ensure_ascii=False)


def compact_observations(messages, keep=4):
    """Preserve assistant calls and their result IDs. OpenCode keeps the raw transcript."""
    tools = [index for index, message in enumerate(messages) if message.get("role") == "tool"]
    if not tools:
        return messages, {"masked": 0, "removed_bytes": 0, "stale_reads": 0}
    recent = set(tools[-keep:])
    index = len(messages) - 1
    while index >= 0 and messages[index].get("role") == "tool":
        recent.add(index)
        index -= 1
    calls, changed = {}, {}
    for index, message in enumerate(messages):
        if message.get("role") != "assistant" or not isinstance(message.get("tool_calls"), list):
            continue
        for call in message["tool_calls"]:
            if not isinstance(call, dict) or not isinstance(call.get("id"), str):
                continue
            name, args = tool_arguments(call)
            calls[call["id"]] = name, args
            if name in {"edit", "write"}:
                path = workspace_path(args.get("filePath"))
                if path:
                    changed[path] = index
            if name == "apply_patch" and isinstance(args.get("patchText"), str):
                for path in PATCH_PATH.findall(args["patchText"]):
                    changed[workspace_path(path)] = index
    output = list(messages)
    stats = {"masked": 0, "removed_bytes": 0, "stale_reads": 0}
    for index in tools:
        message = messages[index]
        call_id, content = message.get("tool_call_id"), message.get("content")
        if not isinstance(call_id, str) or not isinstance(content, str):
            continue
        name, args = calls.get(call_id, (None, {}))
        paths = [workspace_path(block[1]) for block in SOURCE_BLOCK.finditer(content)] if name == "inspect_code" else []
        if name == "read":
            paths.append(workspace_path(args.get("filePath")))
        stale = any(changed.get(path, -1) > index for path in paths)
        if index in recent and not stale:
            continue
        reference = {key: args[key] for key in ("filePath", "path", "offset", "limit", "pattern", "selector", "target")
                     if type(args.get(key)) in (str, int)}
        label = f"{name} {json.dumps(reference, ensure_ascii=False)[:420]} (call {call_id[:96]})"
        if name in SEARCH_TOOLS:
            replacement = (f"Earlier observation: {label}.\n"
                           "Source may have changed. Re-read the current file before editing."
                           if stale else f"Earlier observation folded: {label}. Repeat the tool if needed.")
        elif name == "run_tests":
            shortened = summarize_test(content)
            if shortened is None:
                continue
            replacement = f"Earlier test result: {label}\n{shortened}"
        else:
            continue
        delta = len(content.encode()) - len(replacement.encode())
        if delta > 0 or stale:
            output[index] = {**message, "content": replacement}
            stats["masked"] += 1
            stats["stale_reads"] += int(stale)
            stats["removed_bytes"] += delta
    return output, stats


def source_rows(content):
    for block in SOURCE_BLOCK.finditer(content):
        path = posixpath.normpath(workspace_path(block[1]))
        for line in block[2].split("\n"):
            if SOURCE_LINE.fullmatch(line):
                yield path, line


def filter_source_observations(messages, original):
    """Remove overlap from model-visible observations and detect repeated search rounds."""
    calls, rounds, observations = {}, [], []
    epoch = 0
    for i, message in enumerate(original):
        issued = message.get("tool_calls") if message.get("role") == "assistant" else None
        if isinstance(issued, list) and issued:
            group = {}
            for call in issued:
                if isinstance(call, dict) and isinstance(call.get("id"), str):
                    name, _ = tool_arguments(call)
                    group[call["id"]] = name if isinstance(name, str) else ""
            epoch += int(bool(WRITE_TOOLS.intersection(group.values())))
            batch = {"names": group, "results": []}
            rounds.append(batch)
            for key, name in group.items():
                calls[key] = (name, epoch, batch)
        key = message.get("tool_call_id")
        content = message.get("content")
        if message.get("role") == "tool" and isinstance(key, str) and isinstance(content, str) and key in calls:
            name, version, batch = calls[key]
            batch["results"].append((name, version, content))
            if name in SOURCE_TOOLS and not WRITE_TOOLS.intersection(batch["names"].values()):
                observations.append((i, version))

    visible = set()
    filtered = list(messages)
    stats = {"duplicate_lines": 0, "duplicate_bytes": 0, "search_reminder": 0}
    for index, version in reversed(observations):
        content = messages[index].get("content")
        if not isinstance(content, str):
            continue
        duplicates = 0

        def remove_overlap(block):
            nonlocal duplicates
            path = posixpath.normpath(workspace_path(block[1]))
            rows = [row for row in block[2].split("\n") if (version, path, row) not in visible]
            removed = block[2].count("\n") + 1 - len(rows)
            if not removed:
                return block[0]
            duplicates += removed
            return (block[0][:block.start(2) - block.start()] + "\n".join(rows)
                    + "\n[Repeated lines are present in a later result.]\n</content>")

        excerpt = SOURCE_BLOCK.sub(remove_overlap, content)
        saved = len(content.encode()) - len(excerpt.encode())
        if duplicates and saved > 0:
            filtered[index] = {**messages[index], "content": excerpt}
            stats["duplicate_lines"] += duplicates
            stats["duplicate_bytes"] += saved
        visible.update((version, path, line) for path, line in source_rows(content))

    seen, stopped = set(), 0
    for batch in rounds:
        names, results = batch["names"], batch["results"]
        if len(names) != len(results) or not names or not set(names.values()) <= SEARCH_TOOLS:
            stopped = 0
            continue
        found = set()
        for name, version, content in results:
            if name in SOURCE_TOOLS:
                found.update((version, path, line) for path, line in source_rows(content))
            elif content.strip() and content.strip() != "No files found":
                found.add((version, name, content))
        stopped = stopped + 1 if not found - seen else 0
        seen.update(found)
    if stopped >= 2 and filtered and filtered[-1].get("role") == "tool":
        content = filtered[-1].get("content")
        if isinstance(content, str):
            filtered[-1] = {**filtered[-1], "content": content + (
                "\n\nThe last two search rounds added no new source evidence. If a fact is still missing, "
                "look up that specific symbol, line range, or test. If the cause is clear, edit and verify it.")}
            stats["search_reminder"] = 1
    return filtered, stats
