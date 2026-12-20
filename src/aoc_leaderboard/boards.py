"""Leaderboard queries: derive scores from stored samples. Nothing here is persisted."""

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session, object_session, selectinload

from .models import Entry, Job, Puzzle, PuzzleInput, Result, Submission
from .scoring import Score, geometric_ratio, overall, rank, score


# What a board ranks by: wall time (ns) and peak resident memory (KiB) from the measured runs, or
# code size (tokens) from the source. Only passing submissions are ranked.
METRICS = {"time": "time", "memory": "peak memory", "size": "code size"}


@dataclass
class Outcome:
    """A submission's newest result on one input of its puzzle."""
    input: PuzzleInput
    result: Result | None
    current: bool  # measured against the input's current file and answer
    time: Score | None = None  # wall time, ns (timed inputs that passed)
    memory: Score | None = None  # peak resident memory, KiB

    @property
    def status(self) -> str:
        if self.result is None:
            return "pending"
        if not self.current:
            return "stale"
        if self.result.status == "ok" and self.input.timed and self.time is None:
            return "incomplete"  # passed, but not with the puzzle's number of timed runs
        return self.result.status


def puzzle_runs(puzzle: Puzzle, default: int) -> int:
    return puzzle.runs or default


def newest_result(submission: Submission, puzzle_input: PuzzleInput) -> Result | None:
    done = [j for j in submission.jobs if j.input_id == puzzle_input.id and j.result is not None]
    return max(done, key=lambda j: j.id).result if done else None


def measured_current_input(result: Result, puzzle_input: PuzzleInput) -> bool:
    """True if the result was measured against the input's current file and answer."""
    report = result.report or {}
    return report.get("input_sha256") == puzzle_input.input_sha256 \
        and report.get("expected_sha256") == puzzle_input.expected_sha256


def _sample_score(result: Result, runs: int, field: str) -> Score | None:
    values = [getattr(s, field) for s in result.samples if s.phase == "measured" and s.status == "ok"]
    if len(values) != runs or any(v is None for v in values):
        return None
    return score(values)


def outcomes(submission: Submission, runs: int) -> list[Outcome]:
    """One outcome per input of the submission's puzzle, in the puzzle's input order."""
    puzzle = submission.entry.puzzle
    expected_runs = puzzle_runs(puzzle, runs)
    found = []
    for puzzle_input in puzzle.inputs:
        result = newest_result(submission, puzzle_input)
        current = result is not None and measured_current_input(result, puzzle_input)
        outcome = Outcome(puzzle_input, result, current)
        if current and result.status == "ok" and puzzle_input.timed:
            outcome.time = _sample_score(result, expected_runs, "wall_time_ns")
            outcome.memory = _sample_score(result, expected_runs, "max_rss_kib")
        found.append(outcome)
    return found


def passed(found: list[Outcome]) -> bool:
    """Correct on every input, with complete timings on every timed input."""
    return any(o.input.timed for o in found) and all(o.status == "ok" for o in found)


def overall_status(found: list[Outcome]) -> str:
    """One word for a version: ok, pending, or the first failure in input order."""
    if passed(found):
        return "ok"
    failed = [o.status for o in found if o.status not in ("ok", "pending", "stale")]
    if failed:
        return failed[0]
    return "stale" if any(o.status == "stale" for o in found) else "pending"


def headline_result(submission: Submission, runs: int) -> Result | None:
    """The result to explain a version by: its first failure, else its newest result."""
    for o in outcomes(submission, runs):
        if o.current and o.result.status != "ok":
            return o.result
    done = [j for j in submission.jobs if j.result is not None]
    return max(done, key=lambda j: j.id).result if done else None


def result_is_stale(submission: Submission) -> bool:
    """Some input's newest result was measured against an input that has since been replaced."""
    for puzzle_input in submission.entry.puzzle.inputs:
        result = newest_result(submission, puzzle_input)
        if result is not None and result.report is not None and not measured_current_input(result, puzzle_input):
            return True
    return False


@dataclass
class Scored:
    submission: Submission
    result: Result | None
    score: Score  # wall time in ns, or with several timed inputs the geometric mean ratio to the best
    memory: Score | None = None  # peak memory in KiB, or a ratio like score
    inputs: list[Outcome] = field(default_factory=list)  # timed inputs, in order
    multi: bool = False  # score and memory are ratios over several inputs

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


@dataclass(frozen=True)
class Filter:
    """Which submissions a board counts. Empty fields match everything."""
    language: str = ""
    category: str = ""

    def matches(self, submission: Submission) -> bool:
        return (not self.language or (submission.language or "").casefold() == self.language.casefold()) \
            and (not self.category or submission.category == self.category)


def _puzzle_submissions(puzzle: Puzzle):
    return (select(Submission).join(Entry).where(Entry.puzzle_id == puzzle.id)
            .options(selectinload(Submission.jobs).selectinload(Job.result).selectinload(Result.samples),
                     selectinload(Submission.entry).selectinload(Entry.user),
                     selectinload(Submission.entry).selectinload(Entry.puzzle).selectinload(Puzzle.inputs)))


def scored_submissions(session: Session, puzzle: Puzzle, runs: int, only: Filter = Filter(),
                       input_id: int | None = None) -> list[Scored]:
    """Every passing submission the filter keeps, scored on the puzzle's timed inputs. With one timed
    input (or `input_id` naming one) scores are that input's time and memory; with several they are
    geometric mean ratios to the best among these submissions on each input."""
    return score_passing(passing_submissions(session, puzzle, runs, only), input_id)


def passing_submissions(session: Session, puzzle: Puzzle, runs: int, only: Filter = Filter()
                       ) -> list[tuple[Submission, list[Outcome], Result | None]]:
    passing = []
    for submission in session.scalars(_puzzle_submissions(puzzle)):
        if not only.matches(submission):
            continue
        found = outcomes(submission, runs)
        if passed(found):
            timed = [o for o in found if o.input.timed]
            passing.append((submission, timed, headline_result(submission, runs)))
    return passing


def score_passing(passing: list[tuple[Submission, list[Outcome], Result | None]],
                  input_id: int | None = None) -> list[Scored]:
    if not passing:
        return []
    timed_ids = [o.input.id for o in passing[0][1]]
    if input_id is not None or len(timed_ids) == 1:
        position = timed_ids.index(input_id) if input_id in timed_ids else 0
        return [Scored(s, result, timed[position].time, timed[position].memory, timed)
                for s, timed, result in passing]
    best_time = [min(t[i].time.mean_ns for _, t, _ in passing) for i in range(len(timed_ids))]
    with_memory = [t for _, t, _ in passing if all(o.memory is not None for o in t)]
    best_memory = [min(t[i].memory.mean_ns for t in with_memory) for i in range(len(timed_ids))] \
        if with_memory else []
    scored = []
    for s, timed, result in passing:
        time = geometric_ratio([o.time for o in timed], best_time)
        memory = geometric_ratio([o.memory for o in timed], best_memory) \
            if best_memory and all(o.memory is not None for o in timed) else None
        scored.append(Scored(s, result, time, memory, timed, multi=True))
    return scored


@dataclass
class TimedOutSubmission:
    submission: Submission
    timed: dict[int, Outcome]
    timeouts: list[PuzzleInput]


def timed_out_submissions(session: Session, puzzle: Puzzle, runs: int,
                          only: Filter = Filter()) -> list[TimedOutSubmission]:
    """Show completed timings for current submissions whose only failures are timeouts."""
    query = (_puzzle_submissions(puzzle)
             .where(Submission.jobs.any(Job.result.has(Result.status == "timeout")))
             .order_by(Submission.created_at.desc(), Submission.id.desc()))
    rows = []
    for submission in session.scalars(query):
        if not only.matches(submission):
            continue
        found = outcomes(submission, runs)
        timeouts = [o.input for o in found if o.status == "timeout"]
        if timeouts and any(o.time is not None for o in found) and all(o.status in ("ok", "timeout") for o in found):
            rows.append(TimedOutSubmission(submission, {o.input.id: o for o in found if o.input.timed}, timeouts))
    return rows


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
          only: Filter = Filter(), metric: str = "time", input_id: int | None = None) -> list[tuple[int, Scored]]:
    """view='pb': one row per user (personal best). view='entries': best version of every named entry.
    Ranks are among the submissions the filter keeps, by the metric (time or memory); a personal
    best is the user's best submission by that metric."""
    return _rank_board(scored_submissions(session, puzzle, runs, only, input_id), view, metric)


def _rank_board(scored: list[Scored], view: str, metric: str) -> list[tuple[int, Scored]]:
    if view == "entries":
        best = best_by(scored, lambda s: s.submission.entry_id, metric)
    else:
        best = best_by(scored, lambda s: s.submission.entry.user_id, metric)
    ranked = rank({key: item.value(metric) for key, item in best.items()})
    return [(position, best[key]) for position, key, _ in ranked]


def puzzle_input_boards(scored: list[Scored], puzzle: Puzzle, view: str,
                        metric: str) -> dict[int, list[tuple[int, Scored]]]:
    """Rank the overall board and each input using one set of eligible submissions."""
    panels = {0: _rank_board(scored, view, metric)}
    timed = puzzle.timed_inputs
    if len(timed) > 1:
        for position, puzzle_input in enumerate(timed):
            rows = [Scored(row.submission, row.result, row.inputs[position].time, row.inputs[position].memory)
                    for row in scored]
            panels[puzzle_input.id] = _rank_board(rows, view, metric)
    return panels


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


def pb_history(entry: Entry, runs: int) -> list[tuple[Submission, Score | None, bool, str]]:
    """Each version with its score (as on the board), whether it set a new best for the entry,
    and its overall status."""
    session = object_session(entry)
    scores = {item.submission.id: item for item in scored_submissions(session, entry.puzzle, runs)} \
        if session is not None else {}
    history, best = [], None
    for submission in entry.submissions:
        item = scores.get(submission.id)
        value = item.score if item else None
        improved = value is not None and (best is None or value.mean_ns < best)
        if improved:
            best = value.mean_ns
        history.append((submission, value, improved, overall_status(outcomes(submission, runs))))
    return history
