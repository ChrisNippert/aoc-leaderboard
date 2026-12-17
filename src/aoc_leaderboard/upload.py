"""Turn an uploaded project (archive or browser folder upload) into a stored, versioned submission."""

import importlib.util
import re
import stat
import tarfile
import tempfile
import tomllib
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import Settings
from .models import Entry, Job, Puzzle, PuzzleInput, Submission, User
from .storage import Storage
from .treehash import IGNORED_DIRS, tree_hash

ENTRY_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
LANGUAGE = re.compile(r"^[A-Za-z0-9+#._ -]{1,40}$")
MANIFEST_LANGUAGES = {"cargo": "Rust", "npm": "JavaScript", "nuget": ".NET", "pypi": "Python"}
EXTENSION_LANGUAGES = {
    ".c": "C", ".cc": "C++", ".cpp": "C++", ".cxx": "C++", ".rs": "Rust", ".zig": "Zig", ".go": "Go",
    ".py": "Python", ".js": "JavaScript", ".ts": "TypeScript", ".java": "Java", ".kt": "Kotlin",
    ".cs": "C#", ".hs": "Haskell", ".ml": "OCaml", ".nim": "Nim", ".jl": "Julia", ".odin": "Odin",
    ".s": "Assembly", ".asm": "Assembly", ".f90": "Fortran", ".d": "D", ".swift": "Swift", ".rb": "Ruby",
}


class UploadError(ValueError):
    pass


class Duplicate(UploadError):
    def __init__(self, submission: Submission):
        super().__init__(f"identical to v{submission.version} of this entry")
        self.submission = submission


@dataclass
class Limits:
    max_bytes: int
    max_files: int

    @classmethod
    def from_settings(cls, settings: Settings) -> "Limits":
        return cls(settings.max_tree_mib << 20, settings.max_files)


def _safe_relative(name: str) -> PurePosixPath | None:
    """Normalize an archive member name; None for entries to skip (like ./ or ignored dirs)."""
    name = name.replace("\\", "/")
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or any(ord(c) < 32 for c in name):
        raise UploadError(f"unsafe path in upload: {name!r}")
    parts = [p for p in path.parts if p != "."]
    if not parts or any(p in IGNORED_DIRS for p in parts) or parts[0] == "__MACOSX":
        return None
    return PurePosixPath(*parts)


class _Writer:
    def __init__(self, root: Path, limits: Limits):
        self.root, self.limits, self.bytes, self.files = root, limits, 0, 0

    def add(self, name: str, data: bytes, executable: bool = False) -> None:
        relative = _safe_relative(name)
        if relative is None:
            return
        self.files += 1
        self.bytes += len(data)
        if self.files > self.limits.max_files:
            raise UploadError(f"too many files (limit {self.limits.max_files})")
        if self.bytes > self.limits.max_bytes:
            raise UploadError(f"project too large (limit {self.limits.max_bytes >> 20} MiB)")
        target = self.root / relative
        if target.exists():
            raise UploadError(f"duplicate path in upload: {relative}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(0o755 if executable else 0o644)


def unpack_archive(archive: Path, filename: str, destination: Path, limits: Limits) -> None:
    writer = _Writer(destination, limits)
    lower = filename.lower()
    if lower.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                if info.is_dir():
                    continue
                mode = info.external_attr >> 16
                if stat.S_IFMT(mode) and not stat.S_ISREG(mode):
                    raise UploadError(f"only regular files are allowed: {info.filename}")
                if info.file_size > limits.max_bytes:
                    raise UploadError("project too large")
                writer.add(info.filename, z.read(info), bool(mode & 0o111))
    elif lower.endswith((".tar.gz", ".tgz", ".tar", ".tar.xz", ".tar.zst", ".tar.bz2")):
        try:
            with tarfile.open(archive, "r:*") as t:
                for member in t:
                    if member.isdir():
                        continue
                    if not member.isfile():
                        raise UploadError(f"only regular files are allowed: {member.name}")
                    if member.size > limits.max_bytes:
                        raise UploadError("project too large")
                    writer.add(member.name, t.extractfile(member).read(), bool(member.mode & 0o111))
        except tarfile.TarError as error:
            raise UploadError(f"could not read archive: {error}") from error
    else:
        raise UploadError("upload a .tar.gz, .tgz, .tar or .zip archive, or a folder")
    if writer.files == 0:
        raise UploadError("upload contains no files")


def write_folder(files: list[tuple[str, bytes]], destination: Path, limits: Limits) -> None:
    writer = _Writer(destination, limits)
    for name, data in files:
        writer.add(name, data)
    if writer.files == 0:
        raise UploadError("upload contains no files")


def strip_wrapper(root: Path) -> Path:
    """If everything sits in one top-level directory (common for archives and folder uploads), use it."""
    while True:
        children = list(root.iterdir())
        if len(children) == 1 and children[0].is_dir():
            root = children[0]
        else:
            return root


def load_fetch_manifest(prog_bench_dir: Path):
    path = Path(prog_bench_dir) / "tools" / "fetch_manifest.py"
    spec = importlib.util.spec_from_file_location("prog_bench_fetch_manifest", path)
    if spec is None or not path.is_file():
        raise RuntimeError(f"fetch_manifest.py not found at {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@dataclass
class ProjectInfo:
    prepare: str
    run: str
    language: str | None
    manifest: dict | None


def inspect_project(root: Path, prog_bench_dir: Path) -> ProjectInfo:
    config = {}
    if (root / "submission.toml").is_file():
        try:
            config = tomllib.loads((root / "submission.toml").read_text())
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
            raise UploadError(f"submission.toml: {error}") from error
    prepare = config.get("prepare", "prepare.sh")
    run = config.get("run", "run")
    for key, value in (("prepare", prepare), ("run", run)):
        if not isinstance(value, str):
            raise UploadError(f"submission.toml: {key} must be a string")
        relative = _safe_relative(value)
        if relative is None or str(relative) != value:
            raise UploadError(f"submission.toml: {key} must be a plain relative path")
    if not (root / prepare).is_file():
        raise UploadError(f"build script {prepare!r} not found in the project")

    extras = {}
    if (root / "downloads.toml").is_file():
        try:
            extras = tomllib.loads((root / "downloads.toml").read_text())
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
            raise UploadError(f"downloads.toml: {error}") from error
    try:
        manifest = load_fetch_manifest(prog_bench_dir).discover_manifest(root, extras=extras) or None
    except ValueError as error:
        raise UploadError(f"dependency manifest: {error}") from error

    language = config.get("language")
    if language is not None and (not isinstance(language, str) or not LANGUAGE.match(language)):
        raise UploadError("submission.toml: language must be a short name")
    return ProjectInfo(prepare, run, language or guess_language(root, manifest), manifest)


def guess_language(root: Path, manifest: dict | None) -> str | None:
    for key, name in MANIFEST_LANGUAGES.items():
        if manifest and manifest.get(key):
            return name
    counts: dict[str, int] = {}
    for path in root.rglob("*"):
        language = EXTENSION_LANGUAGES.get(path.suffix.lower())
        if language and path.is_file():
            counts[language] = counts.get(language, 0) + path.stat().st_size
    return max(counts, key=counts.get) if counts else None


def create_submission(
    session: Session, storage: Storage, settings: Settings, *,
    user: User, puzzle: Puzzle, entry_name: str, project_root: Path,
) -> Submission:
    """Validate, deduplicate, store and enqueue. project_root is an unpacked, validated tree."""
    if not ENTRY_NAME.match(entry_name):
        raise UploadError("entry name: lowercase letters, digits, '.', '_' or '-', up to 64 characters")
    root = strip_wrapper(project_root)
    info = inspect_project(root, settings.prog_bench_dir)
    digest = tree_hash(root)

    entry = session.scalar(select(Entry).where(
        Entry.user_id == user.id, Entry.puzzle_id == puzzle.id, Entry.name == entry_name))
    if entry is not None:
        existing = session.scalar(select(Submission).where(
            Submission.entry_id == entry.id, Submission.tree_hash == digest))
        if existing is not None:
            raise Duplicate(existing)
    else:
        entry = Entry(user=user, puzzle=puzzle, name=entry_name)
        session.add(entry)
        session.flush()

    official = session.scalar(select(PuzzleInput).where(
        PuzzleInput.puzzle_id == puzzle.id, PuzzleInput.kind == "official"))
    if official is None:
        raise UploadError("this puzzle has no official input yet")

    storage.store_tree(root, digest)
    version = (session.scalar(select(func.max(Submission.version)).where(Submission.entry_id == entry.id)) or 0) + 1
    submission = Submission(
        entry=entry, version=version, tree_hash=digest, prepare_script=info.prepare,
        run_path=info.run, language=info.language, manifest=info.manifest,
    )
    session.add(submission)
    session.add(Job(submission=submission, input=official, kind="official", state="held"))
    session.commit()
    return submission


def same_tree_elsewhere(session: Session, user: User, puzzle: Puzzle, digest: str, entry_name: str) -> list[Entry]:
    """Other entries of this user on this puzzle that already hold the same tree (for a warning)."""
    return list(session.scalars(
        select(Entry).join(Submission).where(
            Entry.user_id == user.id, Entry.puzzle_id == puzzle.id,
            Entry.name != entry_name, Submission.tree_hash == digest)
    ).unique())


def new_workspace() -> tempfile.TemporaryDirectory:
    return tempfile.TemporaryDirectory(prefix="aoc-upload-")
