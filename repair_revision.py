"""Link a review to its parent diff and previously verified behavior."""

from collections import deque
import hashlib
import json

from repair_diff import diff_lines


MAX_CHECKS = 24


def parent_evidence(store, parent):
    """Resolve only the selected branch, using artifacts from verified ancestors."""
    version = store.version(parent["id"])
    info = {"task": parent["id"], "version": version["number"], "reviews": [],
            "checks": [], "complete": True}
    known = set()
    row = parent
    while row is not None:
        verification = json.loads(row["verification"] or "{}")
        if row["id"] == info["task"] and (after := verification.get("after")):
            info["after"] = {key: after.get(key) for key in ("count", "status", "exit")}
        if row["state"] == "passed" and verification.get("passed"):
            if version["feedback"] and len(info["reviews"]) < 6:
                review = json.loads(version["feedback"])
                info["reviews"].append({"version": version["number"], "comment": review["comment"]})
            reproduction = verification.get("self_test", {})
            quality = verification.get("test_quality", {})
            candidates = []
            if reproduction.get("status") == "reproduced" and verification.get("reproduction_after"):
                candidates.append(("test_reproduction.py", reproduction.get("code"), reproduction.get("sha256")))
            if quality.get("independent_replay", {}).get("passed"):
                manifest = quality.get("frozen_manifest", {})
                candidates.extend((item["filename"], item.get("code"), manifest.get(item["filename"]))
                                  for item in quality.get("supplements", []))
            for filename, code, digest in candidates:
                if digest in known:
                    continue
                if (not isinstance(code, str) or len(code.encode()) > 16000
                        or hashlib.sha256(code.encode()).hexdigest() != digest
                        or len(info["checks"]) >= MAX_CHECKS):
                    info["complete"] = False
                    continue
                known.add(digest)
                info["checks"].append({"version": version["number"], "filename": filename,
                                       "code": code, "sha256": digest})
        base = version["base"]
        row = store.owned_task(parent["owner"], base) if base else None
        if row is not None:
            version = store.version(row["id"])
    return info


def review_location(patch, review):
    """For a removed line, use the nearest mapped line within its own hunk."""
    if not review or not patch:
        return review, ""
    nearby = deque(maxlen=7)
    found = False
    following = []
    for row in diff_lines(patch):
        text = row["text"]
        if text.startswith(("diff --git ", "@@ ")):
            if found:
                break
            nearby.clear()
        if found:
            following.append(row)
            if len(following) >= 7:
                break
        elif (row.get("file"), row.get("side"), row.get("line")) == (
                review["file"], review["side"], review["line"]):
            found = True
            selected = row
        else:
            nearby.append(row)
    if not found:
        return review, ""
    rows = [*nearby, selected, *following]
    anchor = review
    if review["side"] == "old":
        mapped = next((row for row in [*following, *reversed(nearby)] if row.get("side") == "new"), None)
        if mapped:
            anchor = {**review, "file": mapped["file"], "line": mapped["line"], "side": "new"}
    excerpt = "\n".join(("> " if row is selected else "  ") + row["text"][:200] for row in rows)
    return anchor, f"Parent diff around {review['file']}:{review['line']} ({review['side']})\n{excerpt}"


def prepare_parent_checks(folder, evidence):
    if not evidence:
        return None
    directory = folder / "parent-checks"
    directory.mkdir(mode=0o700)
    manifest = {}
    complete = evidence["complete"]
    for index, check in enumerate(evidence["checks"], 1):
        name = f"test_parent_{index:02d}.py"
        code = check["code"].encode()
        digest = hashlib.sha256(code).hexdigest()
        if digest != check["sha256"]:
            complete = False
            continue
        (directory / name).write_bytes(code)
        manifest[name] = digest
    return {"directory": directory, "manifest": manifest, "complete": complete,
            "version": evidence["version"]}
