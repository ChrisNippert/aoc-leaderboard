"""Content hash of a submission tree, for deduplication and content-addressed storage."""

import hashlib
import os
import stat
from pathlib import Path

IGNORED_DIRS = frozenset({".git", "target", "node_modules", "__pycache__", ".venv", "zig-cache", ".zig-cache"})


def tree_hash(root: Path) -> str:
    """sha256 over sorted (relative path, executable bit, content sha256) records.

    Symlinks and special files are rejected; ignored directories are skipped.
    Only the executable bit of the mode counts, so umask differences don't matter.
    """
    records = []
    for directory, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
        for name in dirnames + filenames:
            path = Path(directory, name)
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise ValueError(f"symlinks are not allowed: {path.relative_to(root)}")
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                raise ValueError(f"unsupported file type: {path.relative_to(root)}")
        for name in filenames:
            path = Path(directory, name)
            with path.open("rb") as file:
                digest = hashlib.file_digest(file, "sha256").hexdigest()
            executable = "x" if path.stat().st_mode & 0o111 else "-"
            records.append(f"{path.relative_to(root).as_posix()}\0{executable}\0{digest}\n")
    outer = hashlib.sha256()
    for record in sorted(records):
        outer.update(record.encode())
    return outer.hexdigest()
