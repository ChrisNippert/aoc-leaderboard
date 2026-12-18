"""Private on-disk storage under data_dir: source blobs, puzzle inputs and job work dirs."""

import io
import shutil
import tarfile
from pathlib import Path


class Storage:
    def __init__(self, data_dir: Path):
        self.root = Path(data_dir)

    # --- source blobs, content-addressed by tree hash ---

    def blob_path(self, tree_hash: str) -> Path:
        return self.root / "blobs" / tree_hash[:2] / f"{tree_hash}.tar.gz"

    def store_tree(self, tree: Path, tree_hash: str) -> Path:
        """Write a reproducible tar.gz of a validated tree (no links, normalized owners and times)."""
        target = self.blob_path(tree_hash)
        if target.exists():
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".tmp")
        with tarfile.open(temporary, "w:gz", format=tarfile.PAX_FORMAT) as archive:
            for path in sorted(tree.rglob("*")):
                info = archive.gettarinfo(path, arcname=path.relative_to(tree).as_posix())
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                info.mtime = 0
                info.mode = 0o755 if path.is_dir() or info.mode & 0o111 else 0o644
                if path.is_file():
                    with path.open("rb") as file:
                        archive.addfile(info, file)
                else:
                    archive.addfile(info)
        temporary.replace(target)
        return target

    def extract_tree(self, tree_hash: str, destination: Path) -> None:
        destination.mkdir(parents=True)
        with tarfile.open(self.blob_path(tree_hash), "r:gz") as archive:
            archive.extractall(destination, filter="data")

    def read_file(self, tree_hash: str, relative: str, limit: int = 1 << 20) -> bytes | None:
        with tarfile.open(self.blob_path(tree_hash), "r:gz") as archive:
            try:
                member = archive.getmember(relative)
            except KeyError:
                return None
            if not member.isfile():
                return None
            return archive.extractfile(member).read(limit)

    def list_files(self, tree_hash: str) -> list[tuple[str, int]]:
        with tarfile.open(self.blob_path(tree_hash), "r:gz") as archive:
            return [(m.name, m.size) for m in archive.getmembers() if m.isfile()]

    # --- puzzle inputs (never served) ---

    def input_dir(self, input_id: int) -> Path:
        return self.root / "inputs" / str(input_id)

    def input_files(self, input_id: int) -> tuple[Path, Path]:
        """An input's file and expected answer. Always found by id under the data directory, so a
        database moved to another host (or data_dir) keeps working whatever paths it recorded."""
        directory = self.input_dir(input_id)
        return directory / "input", directory / "expected"

    def save_input(self, input_id: int, data: bytes, expected: bytes) -> tuple[Path, Path]:
        directory = self.input_dir(input_id)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "input").write_bytes(data)
        (directory / "expected").write_bytes(expected)
        return directory / "input", directory / "expected"

    # --- job work dirs ---

    def job_dir(self, job_id: int) -> Path:
        return self.root / "work" / f"job-{job_id}"

    def clean_job(self, job_id: int) -> None:
        shutil.rmtree(self.job_dir(job_id), ignore_errors=True)


def tar_bytes(files: dict[str, bytes]) -> bytes:
    """Helper for tests: build an in-memory tar.gz."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()
