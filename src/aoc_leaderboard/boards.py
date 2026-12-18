"""Leaderboard queries: derive scores from stored samples. Nothing here is persisted."""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .models import Entry, Job, Puzzle, PuzzleInput, Result, Submission
from .scoring import Score, overall, rank, score


# What a board ranks by: wall time (ns) and peak resident memory (KiB) from the measured runs, or
# code size (tokens) from the source. Only passing submissions are ranked.
METRICS = {"time": "time", "memory": "peak memory", "size": "code size"}


@dataclass
class Scored:
    submission: Submission
    result: Result
    score: Score  # wall time, ns
    memory: Score | None = None  # peak resident memory, KiB

    @property
    def size(self) -> Score | None:
        """Code size in tokens, as a score with no spread: equal sizes tie, nothing else does."""
        tokens = self.submission.code_tokens
        return None if tokens is None else Score(float(tokens), 0.0, 1)

    def value(self, metric: str) -> Score | None:
        return self.memory if metric == "memory" else self.size if metric == "size" else self.score

    @property
    def user(self) -> str:
        return self.submission.entry.user.login


def official_result(submission: Submission) -> Result | None:
    """The newest finished official (or rerun) result of a submission."""
    done = [j for j in submission.jobs if j.kind in ("official", "rerun") and j.result is not None]
    return max(done, key=lambda j: j.id).result if done else None


def current_input(puzzle: Puzzle) -> PuzzleInput | None:
    return next((i for i in puzzle.inputs if i.kind == "official"), None)


def measured_current_input(result: Result, puzzle: Puzzle) -> bool:
    """True if the result was measured against the puzzle's current official input and answer."""
    official = current_input(puzzle)
    report = result.report or {}
    return official is not None and report.get("input_sha256") == official.input_sha256 \
        and report.get("expected_sha256") == official.expected_sha256


def result_is_stale(submission: Submission) -> bool:
    result = official_result(submission)
    return result is not None and result.report is not None \
        and not measured_current_input(result, submission.entry.puzzle)


def submission_score(submission: Submission, runs: int, field: str = "wall_time_ns") -> Score | None:
    """Score over the measured runs of the official result: wall time by default, or another
    per-run sample field such as max_rss_kib."""
    result = official_result(submission)
    if result is None or result.status != "ok":
        return None
    if not measured_current_input(result, submission.entry.puzzle):
        return None  # measured against an input that has since been replaced
    values = [getattr(s, field) for s in result.samples if s.phase == "measured" and s.status == "ok"]
    if len(values) != runs or any(v is None for v in values):
        return None
    return score(values)


@dataclass(frozen=True)
class Filter:
    """Which submissions a board counts. Empty fields match everything."""
    language: str = ""
    category: str = ""

    def matches(self, submission: Submission) -> bool:
        return (not self.language or (submission.language or "").casefold() == self.language.casefold()) \
            and (not self.category or submission.category == self.category)


def scored_submissions(session: Session, puzzle: Puzzle, runs: int, only: Filter = Filter()) -> list[Scored]:
    submissions = session.scalars(
        select(Submission).join(Entry).where(Entry.puzzle_id == puzzle.id)
        .options(selectinload(Submission.jobs).selectinload(Job.result).selectinload(Result.samples),
                 selectinload(Submission.entry).selectinload(Entry.user),
                 selectinload(Submission.entry).selectinload(Entry.puzzle).selectinload(Puzzle.inputs))
    ).all()
    scored = []
    for submission in submissions:
        if not only.matches(submission):
            continue
        value = submission_score(submission, runs)
        if value is not None:
            scored.append(Scored(submission, official_result(submission), value,
                                 submission_score(submission, runs, "max_rss_kib")))
    return scored


def best_by(scored: list[Scored], key, metric: str = "time") -> dict:
    """The best item per key by the metric's mean; items without that metric are skipped."""
    best: dict = {}
    for item in scored:
        value = item.value(metric)
        if value is None:
            continue
        k = key(item)
        if k not in best or value.mean_ns < best[k].value(metric).mean_ns:
            best[k] = item
    return best


def board(session: Session, puzzle: Puzzle, runs: int, view: str = "pb",
          only: Filter = Filter(), metric: str = "time") -> list[tuple[int, Scored]]:
    """view='pb': one row per user (personal best). view='entries': best version of every named entry.
    Ranks are among the submissions the filter keeps, by the metric (time or memory); a personal
    best is the user's best submission by that metric."""
    scored = scored_submissions(session, puzzle, runs, only)
    if view == "entries":
        best = best_by(scored, lambda s: s.submission.entry_id, metric)
    else:
        best = best_by(scored, lambda s: s.submission.entry.user_id, metric)
    ranked = rank({key: item.value(metric) for key, item in best.items()})
    return [(position, best[key]) for position, key, _ in ranked]


def standings(session: Session, runs: int, only: Filter = Filter(), metric: str = "time"):
    boards = {}
    for puzzle in session.scalars(select(Puzzle)).all():
        pbs = best_by(scored_submissions(session, puzzle, runs, only), lambda s: s.submission.entry.user, metric)
        boards[puzzle.id] = {user: item.value(metric) for user, item in pbs.items()}
    return overall(boards)


def languages(session: Session, puzzle: Puzzle | None = None) -> list[str]:
    """Distinct languages of submissions (on one puzzle, or all), for filter menus."""
    query = select(Submission.language).where(Submission.language.is_not(None)).distinct()
    if puzzle is not None:
        query = query.join(Entry).where(Entry.puzzle_id == puzzle.id)
    names = {}
    for name in session.scalars(query):
        names.setdefault(name.casefold(), name)
    return sorted(names.values(), key=str.casefold)


def pb_history(entry: Entry, runs: int) -> list[tuple[Submission, Score | None, bool]]:
    """Each version with its score and whether it set a new best for the entry."""
    history, best = [], None
    for submission in entry.submissions:
        value = submission_score(submission, runs)
        improved = value is not None and (best is None or value.mean_ns < best)
        if improved:
            best = value.mean_ns
        history.append((submission, value, improved))
    return history
