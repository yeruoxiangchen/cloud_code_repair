"""Export small install-generated metadata from a pinned benchmark image.

Executed only inside the official image. Git-tracked source comes from git
archive; this supplement preserves ignored files needed by editable installs.
"""

import hashlib
import json
from pathlib import Path
import subprocess
import tarfile

root = Path("/testbed")
candidates = []
for directory in (root, root / "src"):
    if directory.is_dir():
        for metadata in sorted(directory.glob("*.egg-info")):
            candidates.extend(sorted(metadata.rglob("*")) if metadata.is_dir() else [metadata])
for name in ("src/_pytest/_version.py", "_pytest/_version.py"):
    candidates.append(root / name)

files, total = [], 0
with tarfile.open("/tmp/swt-runtime.tar", "w") as archive:
    for path in candidates:
        if not path.is_file() or path.is_symlink():
            continue
        relative = str(path.relative_to(root))
        tracked = subprocess.run(["git", "-C", str(root), "ls-files", "--error-unmatch", "--", relative],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
        if tracked:
            continue
        content = path.read_bytes()
        total += len(content)
        if len(content) > 2 * 1024**2 or total > 8 * 1024**2:
            raise RuntimeError("Image runtime metadata exceeds its transfer budget")
        archive.add(path, arcname=relative, recursive=False)
        files.append({"path": relative, "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()})
Path("/tmp/swt-runtime.json").write_text(json.dumps(files, indent=2))
