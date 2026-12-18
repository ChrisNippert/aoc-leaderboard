"""A participant's profile: personal bests, board positions and a few stats. Nothing is stored."""

from collections import Counter
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import boards
from .models import Entry, Puzzle, Submission, User
from .scoring import Score


@dataclass
class PuzzleStats:
    puzzle: Puzzle
    entries: int
    versions: int
    passing: int  # versions that passed every input
    best: boards.Scored | None = None  # personal best by time
    ranks: dict[str, tuple[int, int] | None] = field(default_factory=dict)  # metric -> (rank, users ranked)
    first: Score | None = None  # first passing version's score
    improvement: float | None = None  # first ÷ best: how much faster the PB is than the first pass

    @property
    def multi(self) -> bool:
        return len(self.puzzle.timed_inputs) > 1


@dataclass
class Profile:
    user: User
    puzzles: list[PuzzleStats]
    versions: int
    passing: int
    finished: int  # versions with a final status (not pending)
    languages: list[tuple[str, int]]  # versions per language, most used first
    categories: list[tuple[str, int]]
    standing: tuple[int, int] | None  # overall standings position, of how many
    recent: list[tuple[Submission, str]]  # newest versions with their status
    wins: int = 0  # puzzles where the PB ranks first by time
    podiums: int = 0  # ... in the top three

    @property
    def solved(self) -> int:
        return sum(1 for p in self.puzzles if p.best is not None)

    @property
    def pass_rate(self) -> float | None:
        return self.passing / self.finished if self.finished else None


def _position(rows, user_id: int) -> tuple[int, int] | None:
    for position, row in rows:
        if row.submission.entry.user_id == user_id:
            return position, len(rows)
    return None


def build(session: Session, member: User, runs: int, include_anonymous: bool,
          standings_visible: bool) -> Profile:
    """Stats for `member`. Anonymous puzzles are left out unless `include_anonymous` (the viewer is
    the member or an admin), so a public profile never links a pseudonym to a name."""
    entries = session.scalars(select(Entry).where(Entry.user_id == member.id)).all()
    by_puzzle: dict[int, list[Entry]] = {}
    for entry in entries:
        if include_anonymous or not entry.puzzle.anonymous:
            by_puzzle.setdefault(entry.puzzle_id, []).append(entry)

    stats, statuses, all_versions = [], {}, []
    for puzzle_entries in by_puzzle.values():
        puzzle = puzzle_entries[0].puzzle
        versions = [s for e in puzzle_entries for s in e.submissions]
        all_versions += versions
        for submission in versions:
            statuses[submission.id] = boards.overall_status(boards.outcomes(submission, runs))
        item = PuzzleStats(puzzle, len(puzzle_entries), len(versions),
                           sum(1 for s in versions if statuses[s.id] == "ok"))
        for metric in boards.METRICS:
            item.ranks[metric] = _position(boards.board(session, puzzle, runs, metric=metric), member.id)
        mine = sorted((s for s in boards.scored_submissions(session, puzzle, runs)
                       if s.submission.entry.user_id == member.id), key=lambda s: s.submission.created_at)
        if mine:
            item.best = min(mine, key=lambda s: s.score.mean_ns)
            item.first = mine[0].score
            item.improvement = item.first.mean_ns / item.best.score.mean_ns
        stats.append(item)
    stats.sort(key=lambda p: p.puzzle.sort_key)

    standing = None
    if standings_visible:
        table = boards.standings(session, runs)
        standing = next(((i, len(table)) for i, s in enumerate(table, 1) if s.user.id == member.id), None)

    finished = sum(1 for status in statuses.values() if status not in ("pending", "stale"))
    recent = sorted(all_versions, key=lambda s: s.created_at, reverse=True)[:10]
    time_ranks = [p.ranks.get("time") for p in stats]
    return Profile(
        user=member, puzzles=stats, versions=len(all_versions),
        passing=sum(1 for status in statuses.values() if status == "ok"), finished=finished,
        languages=Counter(s.language or "?" for s in all_versions).most_common(),
        categories=Counter(s.category for s in all_versions).most_common(),
        standing=standing, recent=[(s, statuses[s.id]) for s in recent],
        wins=sum(1 for r in time_ranks if r and r[0] == 1),
        podiums=sum(1 for r in time_ranks if r and r[0] <= 3),
    )
