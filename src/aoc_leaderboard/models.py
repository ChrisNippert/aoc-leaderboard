"""Database schema. Raw prog-bench reports are the source of truth; scores are derived."""

from datetime import UTC, datetime

from sqlalchemy import JSON, BigInteger, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    login: Mapped[str] = mapped_column(String(100), unique=True)  # GitHub login from the proxy
    display_name: Mapped[str | None] = mapped_column(String(200))
    is_admin: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Puzzle(Base):
    __tablename__ = "puzzles"
    __table_args__ = (UniqueConstraint("day", "part"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    day: Mapped[int]
    part: Mapped[int]
    title: Mapped[str | None] = mapped_column(String(200))
    open_at: Mapped[datetime | None]
    inputs: Mapped[list["PuzzleInput"]] = relationship(back_populates="puzzle")


class PuzzleInput(Base):
    """An input/answer pair. Files live under the private data dir and are never served."""

    __tablename__ = "puzzle_inputs"
    id: Mapped[int] = mapped_column(primary_key=True)
    puzzle_id: Mapped[int] = mapped_column(ForeignKey("puzzles.id"))
    kind: Mapped[str] = mapped_column(String(20))  # "official" or "generality"
    input_path: Mapped[str] = mapped_column(String(500))
    expected_path: Mapped[str] = mapped_column(String(500))
    puzzle: Mapped[Puzzle] = relationship(back_populates="inputs")


class Entry(Base):
    """A named line of attempts by one user on one puzzle, e.g. "simd-parser"."""

    __tablename__ = "entries"
    __table_args__ = (UniqueConstraint("user_id", "puzzle_id", "name"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    puzzle_id: Mapped[int] = mapped_column(ForeignKey("puzzles.id"))
    name: Mapped[str] = mapped_column(String(100))
    source_public: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    user: Mapped[User] = relationship()
    puzzle: Mapped[Puzzle] = relationship()
    submissions: Mapped[list["Submission"]] = relationship(back_populates="entry", order_by="Submission.version")


class Submission(Base):
    """One immutable version of an entry. Source is stored once per tree hash."""

    __tablename__ = "submissions"
    __table_args__ = (UniqueConstraint("entry_id", "version"), UniqueConstraint("entry_id", "tree_hash"))
    id: Mapped[int] = mapped_column(primary_key=True)
    entry_id: Mapped[int] = mapped_column(ForeignKey("entries.id"))
    version: Mapped[int]
    tree_hash: Mapped[str] = mapped_column(String(64))
    prepare_script: Mapped[str] = mapped_column(String(200), default="prepare.sh")
    run_path: Mapped[str] = mapped_column(String(200), default="run")
    language: Mapped[str | None] = mapped_column(String(50))
    manifest: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    entry: Mapped[Entry] = relationship(back_populates="submissions")
    jobs: Mapped[list["Job"]] = relationship(back_populates="submission")


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    submission_id: Mapped[int] = mapped_column(ForeignKey("submissions.id"))
    input_id: Mapped[int] = mapped_column(ForeignKey("puzzle_inputs.id"))
    kind: Mapped[str] = mapped_column(String(20), default="official")  # official / generality / rerun
    # held -> queued -> running -> done | failed
    state: Mapped[str] = mapped_column(String(20), default="queued")
    worker: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    claimed_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    submission: Mapped[Submission] = relationship(back_populates="jobs")
    input: Mapped[PuzzleInput] = relationship()
    result: Mapped["Result | None"] = relationship(back_populates="job")


class Result(Base):
    __tablename__ = "results"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id"), unique=True)
    status: Mapped[str] = mapped_column(String(40))
    # Stage that failed when prog-bench wrote no report (fetch/prepare/setup).
    failed_stage: Mapped[str | None] = mapped_column(String(20))
    error: Mapped[str | None]
    log: Mapped[str | None]  # tail of bench stdout+stderr (includes build output)
    rootfs_sha256: Mapped[str | None] = mapped_column(String(64))
    report: Mapped[dict | None] = mapped_column(JSON)  # result.json, verbatim
    job: Mapped[Job] = relationship(back_populates="result")
    samples: Mapped[list["Sample"]] = relationship(back_populates="result")


class Sample(Base):
    """Denormalized copy of each run in the report, for fast queries."""

    __tablename__ = "samples"
    id: Mapped[int] = mapped_column(primary_key=True)
    result_id: Mapped[int] = mapped_column(ForeignKey("results.id"))
    phase: Mapped[str] = mapped_column(String(20))  # verification / warmup / measured
    idx: Mapped[int]
    status: Mapped[str] = mapped_column(String(40))
    wall_time_ns: Mapped[int | None] = mapped_column(BigInteger)
    user_time_ns: Mapped[int | None] = mapped_column(BigInteger)
    system_time_ns: Mapped[int | None] = mapped_column(BigInteger)
    max_rss_kib: Mapped[int | None] = mapped_column(BigInteger)
    host_wall_time_ns: Mapped[int | None] = mapped_column(BigInteger)
    result: Mapped[Result] = relationship(back_populates="samples")
