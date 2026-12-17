"""How `prepare` and `run` from submission.toml are interpreted. Shared by upload checks and the runner.

prepare: if it names a file in the project, that file runs with Bash; otherwise it is a shell
         command (e.g. "make main"), run with `bash -c` from the project directory.
run:     a plain relative path (e.g. "bin/main"), or a path containing "/" followed by simple
         arguments (e.g. "build/day2 4", "./main 4"), is executed directly with those arguments;
         anything else (e.g. "python3 sol.py | cat") becomes a small launcher that cds into the
         project and execs the command. The launcher's /bin/sh startup is included in the timed run.
"""

import re
import shlex

SIMPLE_ARG = re.compile(r"^[A-Za-z0-9._+=,:@%/-]+$")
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


def direct_run(run: str) -> tuple[str, list[str]] | None:
    """(path, args) if run is a plain path plus simple arguments that need no shell, else None."""
    try:
        words = shlex.split(run)
    except ValueError:
        return None
    if not words or " ".join(words) != " ".join(run.split()):
        return None  # quoting or escapes involved: leave it to the shell
    path = plain_path(words[0])
    if path is None or not all(SIMPLE_ARG.match(word) for word in words[1:]):
        return None
    if len(words) > 1 and "/" not in words[0]:
        return None  # "python3 sol.py": a program on PATH, so let the shell find it
    return path, words[1:]


def run_target(run: str) -> tuple[str, list[str]]:
    """What to pass to bench: (--run path, --run-arg values). Uses the launcher when a shell is needed."""
    return direct_run(run) or (LAUNCHER, [])


def launcher_script(run: str) -> str | None:
    """Contents of the launcher for a shell-style run, or None when it runs directly."""
    if direct_run(run) is not None:
        return None
    # ${0%/*} is the launcher's directory, computed by the shell itself (no extra process).
    return f'#!/bin/sh\ncd "${{0%/*}}" || exit 127\nexec {run}\n'
