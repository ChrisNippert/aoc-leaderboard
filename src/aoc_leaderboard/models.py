"""Database schema. Raw prog-bench reports are the source of truth; scores are derived."""

import re
from datetime import UTC, datetime

from sqlalchemy import JSON, BigInteger, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    login: Mapped[str] = mapped_column(String(100), unique=True)  # key-mode name, or GitHub login from the proxy
    display_name: Mapped[str | None] = mapped_column(String(200))
    is_admin: Mapped[bool] = mapped_column(default=False)
    # Key mode: sha256 of the user's access key. The key itself is shown once and never stored.
    key_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    disabled: Mapped[bool] = mapped_column(default=False)
    # Anyone signed in may open the profile page (personal bests and stats, not source code).
    profile_public: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class LoginSession(Base):
    """Key-mode browser session. The cookie holds a random token; only its hash is stored."""

    __tablename__ = "login_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    expires_at: Mapped[datetime]
    user: Mapped[User] = relationship()


class Puzzle(Base):
    __tablename__ = "puzzles"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(100), unique=True)  # e.g. "1-1"
    subtitle: Mapped[str | None] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    # Hide participants' names on this puzzle's board (admins and the owner still see them).
    anonymous: Mapped[bool] = mapped_column(default=False)
    open_at: Mapped[datetime | None]
    # Per-puzzle limits; None uses the site default (config.toml, or the worker's bench.toml).
    runs: Mapped[int | None]  # timed runs per input
    warmup: Mapped[int | None]  # untimed warm-up runs per input
    timeout_seconds: Mapped[float | None]  # per run
    build_timeout_seconds: Mapped[int | None]  # for the build script
    inputs: Mapped[list["PuzzleInput"]] = relationship(
        back_populates="puzzle", order_by="[PuzzleInput.position, PuzzleInput.id]")

    @property
    def timed_inputs(self) -> list["PuzzleInput"]:
        return [i for i in self.inputs if i.timed]

    @property
    def sort_key(self) -> tuple:
        """Natural order, so "2-1" sorts before "10-1"."""
        return tuple((0, int(part), "") if part.isdigit() else (1, 0, part.lower())
                     for part in re.split(r"(\d+)", self.title) if part)


class PuzzleInput(Base):
    """An input/answer pair. Files live under the private data dir and are never served."""

    __tablename__ = "puzzle_inputs"
    id: Mapped[int] = mapped_column(primary_key=True)
    puzzle_id: Mapped[int] = mapped_column(ForeignKey("puzzles.id"))
    # "official": checked, timed and ranked. "generality": only checked for a correct answer.
    kind: Mapped[str] = mapped_column(String(20))
    name: Mapped[str | None] = mapped_column(String(40))  # e.g. "small", "large"
    private: Mapped[bool] = mapped_column(default=False)
    note: Mapped[str | None] = mapped_column(String(200))  # shown to participants, e.g. "~50 MB, generated"
    position: Mapped[int | None]  # display and run order
    input_path: Mapped[str] = mapped_column(String(500))
    expected_path: Mapped[str] = mapped_column(String(500))
    # Workers cache inputs by these digests.
    input_sha256: Mapped[str | None] = mapped_column(String(64))
    expected_sha256: Mapped[str | None] = mapped_column(String(64))
    puzzle: Mapped[Puzzle] = relationship(back_populates="inputs")

    @property
    def timed(self) -> bool:
        return self.kind == "official"

    @property
    def label(self) -> str:
        return self.name or ("input" if self.timed else f"check {self.id}")


class Worker(Base):
    """A benchmark machine that pulls jobs through the worker API."""

    __tablename__ = "workers"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    last_seen_at: Mapped[datetime | None]
    # Free-form details the worker reports (runner version, bench command).
    info: Mapped[dict | None] = mapped_column(JSON)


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


# How a submission was written, as its author discloses it in submission.toml.
CATEGORIES = {"human": "Human", "ai-assisted": "AI assisted", "ai": "AI"}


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
    # Self-disclosed in submission.toml: human, ai-assisted or ai (see CATEGORIES).
    category: Mapped[str] = mapped_column(String(20), default="human")
    # Code size (see codesize.py), measured at upload. None for versions not yet measured.
    code_files: Mapped[int | None]
    code_lines: Mapped[int | None]
    code_tokens: Mapped[int | None]
    code_bytes: Mapped[int | None]
    manifest: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    entry: Mapped[Entry] = relationship(back_populates="submissions")
    jobs: Mapped[list["Job"]] = relationship(back_populates="submission")


class SubmissionActivity(Base):
    """A snapshot of a submission event that survives deletion of the original rows."""

    __tablename__ = "submission_activity"
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    action: Mapped[str] = mapped_column(String(40))
    actor: Mapped[str | None] = mapped_column(String(100))
    submission_id: Mapped[int]
    owner: Mapped[str] = mapped_column(String(100))
    puzzle_title: Mapped[str] = mapped_column(String(100))
    entry_name: Mapped[str] = mapped_column(String(100))
    version: Mapped[int]
    detail: Mapped[str | None] = mapped_column(String(300))

    @classmethod
    def for_submission(cls, submission: Submission, action: str, actor: str | None,
                       detail: str | None = None):
        entry = submission.entry
        return cls(action=action, actor=actor, submission_id=submission.id, owner=entry.user.login,
                   puzzle_title=entry.puzzle.title, entry_name=entry.name, version=submission.version,
                   detail=detail)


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
    # A running job returns to the queue if the worker stops heartbeating.
    lease_expires_at: Mapped[datetime | None]
    attempts: Mapped[int] = mapped_column(default=0)
    # Live step reported by the worker while running, e.g. "prepare" or "measured 3/10".
    progress: Mapped[str | None] = mapped_column(String(100))
    progress_at: Mapped[datetime | None]
    # Keep past output protected even if the input is later made public.
    private_output: Mapped[bool] = mapped_column(default=False)
    private_log: Mapped[bool] = mapped_column(default=False)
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

    @property
    def baseline_host_wall_time_ns(self) -> int | None:
        """Host elapsed time for the whole baseline invocation, when reported."""
        host = (self.report or {}).get("baseline_host")
        elapsed = host.get("wall_time_ns") if isinstance(host, dict) else None
        return elapsed if type(elapsed) is int and elapsed >= 0 else None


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
