# Vendored from prog-bench tools/fetch_manifest.py at commit a6d84ee. Update with scripts/vendor-fetch-manifest.
"""Discover, generate, and validate dependency fetch manifests."""

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tomllib
from urllib.parse import urlsplit


_PROJECT_MODES = ("npm", "cargo", "nuget", "pypi")
_TOP_LEVEL = set(_PROJECT_MODES) | {"apt", "oci", "files"}
_PACKAGE = re.compile(r"[a-z0-9][a-z0-9+.-]+(?:=[0-9][a-zA-Z0-9.+:~_-]*)?\Z")
_OCI = re.compile(r"[a-zA-Z0-9.:-]+/[a-z0-9._/-]+@sha256:[a-f0-9]{64}\Z")
_FILENAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*\Z")
_SHA256 = re.compile(r"[a-fA-F0-9]{64}\Z")
_MARKERS = {
    "npm": ("package.json", "package-lock.json"),
    "cargo": ("Cargo.toml", "Cargo.lock"),
    "nuget": ("packages.lock.json",),
    "pypi": ("requirements.txt",),
}
_SKIP = {".git", ".venv", "__pycache__", "node_modules", "target", "venv"}


def discover_manifest(project, *, extras=None):
    """Return a manifest for a local tree plus explicit apt, oci, and files entries.

    Only recognized dependency metadata is inspected. No submission code or
    package-manager commands run, and no dependencies are downloaded.
    """
    root = Path(project).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("project must be a directory")
    if extras is None:
        extras = {}
    unknown = set(extras) - {"apt", "oci", "files"}
    if unknown:
        raise ValueError(f"extras can only contain apt, oci, and files: {', '.join(sorted(unknown))}")

    found = {mode: [] for mode in _MARKERS}
    for directory, children, filenames in os.walk(root):
        children[:] = sorted(name for name in children if name not in _SKIP)
        path = Path(directory)
        filenames = set(filenames)
        for mode, markers in _MARKERS.items():
            if all(name in filenames and stat.S_ISREG((path / name).lstat().st_mode) for name in markers):
                found[mode].append(path.relative_to(root).as_posix())

    manifest = {mode: sorted(paths) for mode, paths in found.items() if paths}
    manifest.update(extras)
    validate_manifest(manifest)
    return manifest


def render_manifest(manifest):
    """Serialize a manifest using the same validation as the fetch worker."""
    if not validate_manifest(manifest):
        raise ValueError("no dependencies found; omit --fetch for this project")
    lines = []
    for key in (*_PROJECT_MODES, "apt", "oci"):
        if manifest.get(key):
            lines.append(f"{key} = {json.dumps(manifest[key], ensure_ascii=False)}")
    for entry in manifest.get("files", []):
        if lines:
            lines.append("")
        lines.append("[[files]]")
        for key in ("url", "sha256", "filename"):
            lines.append(f"{key} = {json.dumps(entry[key], ensure_ascii=False)}")
    # TOML requires DEL to be escaped even though JSON permits it literally.
    return "\n".join(lines).replace("\x7f", "\\u007f") + "\n"


def write_manifest(project, output, *, extras=None):
    """Generate a manifest at a new path and return its data."""
    manifest = discover_manifest(project, extras=extras)
    contents = render_manifest(manifest)
    with Path(output).open("x", encoding="utf-8") as file:
        file.write(contents)
    return manifest


def _project_path(value, mode):
    if not isinstance(value, str) or not value:
        raise ValueError(f"{mode} entries must be non-empty project-relative paths")
    if "\\" in value or value.startswith("/") or any(ord(char) < 32 for char in value):
        raise ValueError(f"{mode} project path must be relative: {value!r}")
    path = PurePosixPath(value)
    if any(part in ("..", "") for part in value.split("/")):
        raise ValueError(f"unsafe {mode} project path: {value!r}")
    if value != "." and (path.is_absolute() or str(path) != value):
        raise ValueError(f"non-canonical {mode} project path: {value!r}")
    return value


def load_manifest(path):
    """Load a TOML fetch manifest and return validated fetch job dictionaries.

    Project jobs are assigned stable, indexed destinations under their ecosystem
    directory. This keeps their output isolated even for nested or similarly named
    project directories.
    """
    with Path(path).open("rb") as manifest_file:
        return validate_manifest(tomllib.load(manifest_file))


def validate_manifest(data):
    """Return the fetch jobs described by a manifest dictionary."""
    unknown = set(data) - _TOP_LEVEL
    if unknown:
        raise ValueError(f"unknown manifest key(s): {', '.join(sorted(unknown))}")

    jobs = []
    for mode in _PROJECT_MODES:
        entries = data.get(mode, [])
        if not isinstance(entries, list):
            raise ValueError(f"{mode} must be an array of project-relative paths")
        seen = set()
        for index, entry in enumerate(entries, 1):
            project = _project_path(entry, mode)
            if project in seen:
                raise ValueError(f"duplicate {mode} project path: {project!r}")
            seen.add(project)
            jobs.append({
                "mode": mode,
                "args": [],
                "project": project,
                "destination": f"{mode}/{index}",
            })

    apt = data.get("apt", [])
    if not isinstance(apt, list) or any(not isinstance(item, str) or not _PACKAGE.fullmatch(item) for item in apt):
        raise ValueError("apt must be an array of valid package names or name=version pins")
    if apt:
        jobs.append({"mode": "apt", "args": list(apt), "destination": "."})

    oci = data.get("oci", [])
    if not isinstance(oci, list) or any(not isinstance(item, str) or not _OCI.fullmatch(item) for item in oci):
        raise ValueError("oci must be an array of registry-qualified image references pinned by SHA-256 digest")
    for index, reference in enumerate(oci, 1):
        jobs.append({"mode": "oci", "args": [reference], "destination": f"oci/{index}"})

    files = data.get("files", [])
    if not isinstance(files, list):
        raise ValueError("files must be an array of tables")
    filenames = set()
    for entry in files:
        if not isinstance(entry, dict) or set(entry) != {"url", "sha256", "filename"}:
            raise ValueError("each files entry must contain exactly url, sha256, and filename")
        url, digest, filename = entry["url"], entry["sha256"], entry["filename"]
        if not isinstance(url, str) or any(char.isspace() or ord(char) < 32 for char in url):
            raise ValueError("file URLs must be non-empty HTTPS URLs")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None:
            raise ValueError("file URLs must be HTTPS URLs without embedded credentials")
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise ValueError("file sha256 must be exactly 64 hexadecimal characters")
        if not isinstance(filename, str) or not _FILENAME.fullmatch(filename) or filename in (".", ".."):
            raise ValueError(f"invalid file output filename: {filename!r}")
        if filename in filenames:
            raise ValueError(f"duplicate file output filename: {filename!r}")
        filenames.add(filename)
        jobs.append({
            "mode": "file",
            "args": [url, digest, filename],
            "destination": "files",
        })
    return jobs


def main():
    parser = argparse.ArgumentParser(description="Generate a dependency fetch manifest without running submission code.")
    parser.add_argument("project", type=Path, help="project directory to scan")
    parser.add_argument("-o", "--output", type=Path, help="new manifest file; defaults to stdout")
    parser.add_argument("--extras", type=Path, help="TOML file with explicit apt, oci, and files entries")
    args = parser.parse_args()
    try:
        extras = None
        if args.extras:
            with args.extras.open("rb") as file:
                extras = tomllib.load(file)
        if args.output:
            write_manifest(args.project, args.output, extras=extras)
        else:
            print(render_manifest(discover_manifest(args.project, extras=extras)), end="")
    except (OSError, ValueError) as error:
        parser.exit(1, f"manifest generation failed: {error}\n")


if __name__ == "__main__":
    main()
