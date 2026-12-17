"""Leaderboard queries: derive scores from stored samples. Nothing here is persisted."""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .models import Entry, Job, Puzzle, PuzzleInput, Result, Submission
from .scoring import Score, overall, rank, score


@dataclass
class Scored:
    submission: Submission
    result: Result
    score: Score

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


def submission_score(submission: Submission, runs: int) -> Score | None:
    result = official_result(submission)
    if result is None or result.status != "ok":
        return None
    if not measured_current_input(result, submission.entry.puzzle):
        return None  # measured against an input that has since been replaced
    times = [s.wall_time_ns for s in result.samples if s.phase == "measured" and s.status == "ok"]
    if len(times) != runs or any(t is None for t in times):
        return None
    return score(times)


def scored_submissions(session: Session, puzzle: Puzzle, runs: int) -> list[Scored]:
    submissions = session.scalars(
        select(Submission).join(Entry).where(Entry.puzzle_id == puzzle.id)
        .options(selectinload(Submission.jobs).selectinload(Job.result).selectinload(Result.samples),
                 selectinload(Submission.entry).selectinload(Entry.user),
                 selectinload(Submission.entry).selectinload(Entry.puzzle).selectinload(Puzzle.inputs))
    ).all()
    scored = []
    for submission in submissions:
        value = submission_score(submission, runs)
        if value is not None:
            scored.append(Scored(submission, official_result(submission), value))
    return scored


def best_by(scored: list[Scored], key) -> dict:
    best: dict = {}
    for item in scored:
        k = key(item)
        if k not in best or item.score.mean_ns < best[k].score.mean_ns:
            best[k] = item
    return best


def board(session: Session, puzzle: Puzzle, runs: int, view: str = "pb") -> list[tuple[int, Scored]]:
    """view='pb': one row per user (personal best). view='entries': best version of every named entry."""
    scored = scored_submissions(session, puzzle, runs)
    if view == "entries":
        best = best_by(scored, lambda s: s.submission.entry_id)
    else:
        best = best_by(scored, lambda s: s.submission.entry.user_id)
    ranked = rank({key: item.score for key, item in best.items()})
    return [(position, best[key]) for position, key, _ in ranked]


def standings(session: Session, runs: int):
    boards = {}
    for puzzle in session.scalars(select(Puzzle)).all():
        pbs = best_by(scored_submissions(session, puzzle, runs), lambda s: s.submission.entry.user)
        boards[puzzle.id] = {user: item.score for user, item in pbs.items()}
    return overall(boards)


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
