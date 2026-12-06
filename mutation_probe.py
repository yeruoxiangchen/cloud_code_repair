"""Use pinned mutmut operators to build a bounded, deterministic mutation bank.

Runs without importing submitted modules. Candidate source is parsed by mutmut;
every emitted variant is compiled and then executed by the separate sandbox.
"""

import ast
import contextlib
import difflib
import hashlib
import json
import io
from pathlib import Path
import sys

sys.path.insert(0, "/quality-packages")
import mutmut


def generate(spec):
    candidates, rejected, errors = [], 0, []
    module_budget = spec.get("max_module_bytes", 262144)
    for item in spec["targets"]:
        path = Path("/work") / item["path"]
        source = path.read_text()
        if len(source.encode()) > module_budget:
            errors.append({"path": item["path"], "reason": f"module exceeds {module_budget // 1024} KiB mutation budget"})
            continue
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                context = mutmut.Context(source=source, filename=item["path"])
                ids = mutmut.list_mutations(context)
        except (Exception, SystemExit) as exc:
            errors.append({"path": item["path"], "reason": str(exc)[:200]})
            continue
        lines = set(item["lines"])
        for ident in ids:
            if ident.line_number + 1 not in lines:
                continue
            candidates.append((item["path"], source, ident))
    # Select locations before materializing whole-file variants. A large module
    # must not be rebuilt hundreds of times to obtain a 16-element sample.
    first, rest, seen = [], [], set()
    for candidate in candidates:
        path, source, ident = candidate
        location = (path, ident.line_number + 1)
        (rest if location in seen else first).append(candidate)
        seen.add(location)
    bank, attempts = [], 0
    for path, source, ident in first + rest:
        if len(bank) >= spec["limit"] or attempts >= max(16, spec["limit"] * 4):
            break
        attempts += 1
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                variant, count = mutmut.mutate(mutmut.Context(source=source, filename=path, mutation_id=ident))
            compile(variant, path, "exec")
        except (Exception, SystemExit):
            rejected += 1
            continue
        if count != 1 or variant == source:
            rejected += 1
            continue
        key = hashlib.sha256((path + "\0" + variant).encode()).hexdigest()[:16]
        bank.append({"id": key, "path": path, "line": ident.line_number + 1, "source": variant,
            "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
            "diff": "".join(difflib.unified_diff(source.splitlines(True), variant.splitlines(True),
                          fromfile=path, tofile=path, n=2))})
    return {"engine": "mutmut", "version": "2.5.1", "generated": len(candidates), "generated_kind": "operator_candidates",
            "candidate_mutations": len(candidates), "materialized": len(bank),
            "unmaterialized_candidates": len(candidates) - attempts,
            "generation_attempts": attempts, "max_module_bytes": module_budget,
            "invalid": rejected, "errors": errors, "bank": bank}


if __name__ == "__main__":
    spec = json.loads(Path("/spec.json").read_text())
    print(json.dumps(generate(spec), separators=(",", ":")))
