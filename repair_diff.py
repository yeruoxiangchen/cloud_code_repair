"""Addressable old/new source lines in Git's unified text patches."""

import ast
import io
import re

HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def path_name(header):
    value = header.split("\t", 1)[0]
    if value.startswith('"'):
        try:
            # Git quotes non-ASCII path bytes with octal escapes when core.quotePath is on.
            value = ast.literal_eval("b" + value).decode("utf-8", errors="replace")
        except (SyntaxError, ValueError):
            return None
    return value[2:] if value.startswith(("a/", "b/")) else None


def diff_lines(patch):
    old_path = new_path = None
    old_line = new_line = None
    for raw in io.BytesIO(patch):
        text = raw.removesuffix(b"\n").decode("utf-8", errors="replace")
        row = {"text": text}
        if text.startswith("diff --git "):
            old_line = new_line = old_path = new_path = None
        elif match := HUNK.match(text):
            old_line, new_line = map(int, match.groups())
        elif old_line is None:
            if text.startswith("--- "):
                old_path = path_name(text[4:])
            elif text.startswith("+++ "):
                new_path = path_name(text[4:])
        elif text.startswith(("+", "-", " ")):
            if text.startswith("-"):
                if old_path:
                    row.update(file=old_path, side="old", line=old_line)
                old_line += 1
            else:
                if new_path:
                    row.update(file=new_path, side="new", line=new_line)
                new_line += 1
                if text.startswith(" "):
                    old_line += 1
        yield row


def validate_feedback(patch, data):
    file, side, line, comment = (data.get(k) for k in ("file", "side", "line", "comment"))
    if (
        not isinstance(file, str)
        or side not in ("old", "new")
        or type(line) is not int
        or line < 1
        or (not isinstance(comment, str) or not 0 < len(comment.strip()) <= 2000)
    ):
        raise ValueError("请选择差异中的一行并填写 1–2000 字的反馈")
    for row in diff_lines(patch):
        if (row.get("file"), row.get("side"), row.get("line")) == (file, side, line):
            return {
                "file": file,
                "side": side,
                "line": line,
                "text": row["text"][:2000],
                "comment": comment.strip(),
            }
    raise ValueError("所选行不在该版本的差异中")
