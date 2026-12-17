"""How `prepare` and `run` from submission.toml are interpreted. Shared by upload checks and the runner.

prepare: if it names a file in the project, that file runs with Bash; otherwise it is a shell
         command (e.g. "make main"), run with `bash -c` from the project directory.
run:     a plain relative path (e.g. "bin/main") is executed directly by the timing harness;
         anything else (e.g. "python3 sol.py") becomes a small launcher that cds into the project
         and execs the command. The launcher's /bin/sh startup is included in the timed run.
"""

import re
import shlex
from pathlib import Path, PurePosixPath

PLAIN = re.compile(r"^[A-Za-z0-9._+/-]+$")
MAX_LENGTH = 500
LAUNCHER = ".aoc-run"


def plain_path(value: str) -> str | None:
    """Normalized relative path if value is a plain path ("./bin/main" -> "bin/main"), else None."""
    if not PLAIN.match(value):
        return None
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        return None
    parts = [p for p in path.parts if p != "."]
    return "/".join(parts) if parts else None


def validate(key: str, value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a non-empty string")
    if len(value) > MAX_LENGTH or "\0" in value:
        raise ValueError(f"{key} must be at most {MAX_LENGTH} characters")
    return value.strip()


def prepare_script(project: Path, prepare: str) -> str | None:
    """The project file to run with Bash, or None if prepare is a shell command."""
    path = PurePosixPath(prepare)
    if path.is_absolute() or ".." in path.parts or "\n" in prepare:
        return None
    relative = "/".join(part for part in path.parts if part != ".")
    return relative if relative and (project / relative).is_file() else None


def prepare_invocation(project: Path, prepare: str) -> str:
    """Bash line (run from the project copy) that performs the build with $src $deps $out as $1..$3."""
    script = prepare_script(project, prepare)
    if script is not None:
        return f'/bin/bash ./{shlex.quote(script)} "$src" "$deps" "$out"'
    return f'/bin/bash -c {shlex.quote(prepare)} aoc-prepare "$src" "$deps" "$out"'


def run_target(run: str) -> str:
    """What to pass to bench --run: the plain path itself, or the generated launcher."""
    return plain_path(run) or LAUNCHER


def launcher_script(run: str) -> str | None:
    """Contents of the launcher for a command-style run, or None for a plain path."""
    if plain_path(run) is not None:
        return None
    return f'#!/bin/sh\ncd "$(dirname "$0")" || exit 127\nexec {run}\n'
