"""Pure scoring functions over measured samples. Nothing here touches the database."""

import statistics
from dataclasses import dataclass


@dataclass(frozen=True)
class Score:
    """Mean and spread of a per-run measurement. Named for time (ns), but memory scores (KiB)
    use the same fields and the same tie rule."""
    mean_ns: float
    stdev_ns: float  # sample standard deviation (n - 1)
    n: int


def score(times_ns: list[int]) -> Score:
    if not times_ns:
        raise ValueError("no measured samples")
    stdev = statistics.stdev(times_ns) if len(times_ns) > 1 else 0.0
    return Score(statistics.fmean(times_ns), stdev, len(times_ns))


def tied(a: Score, b: Score) -> bool:
    """Rules: |mu_A - mu_B| <= (sigma_A + sigma_B) / 2."""
    return abs(a.mean_ns - b.mean_ns) <= (a.stdev_ns + b.stdev_ns) / 2


def rank(scores: dict[str, Score]) -> list[tuple[int, str, Score]]:
    """Order by mean and assign ranks; an entry tied with the one above shares its rank.

    Ties are not transitive, so this chains adjacent ties: A~B and B~C give all three
    the same rank even if A and C are not tied.
    """
    ordered = sorted(scores.items(), key=lambda item: item[1].mean_ns)
    ranked: list[tuple[int, str, Score]] = []
    for position, (key, value) in enumerate(ordered, start=1):
        if ranked and tied(ranked[-1][2], value):
            ranked.append((ranked[-1][0], key, value))
        else:
            ranked.append((position, key, value))
    return ranked


@dataclass(frozen=True)
class Standing:
    user: str
    problems: int
    mean_rank: float
    mean_speed_ratio: float  # mean of best_mu / user_mu (fastest, or least memory); 1.0 is best


def overall(boards: dict[object, dict[str, Score]]) -> list[Standing]:
    """Aggregate per-puzzle PB boards ({puzzle key: {user: score}}). Missing puzzles are skipped."""
    ranks: dict[str, list[int]] = {}
    ratios: dict[str, list[float]] = {}
    for board in boards.values():
        if not board:
            continue
        fastest = min(s.mean_ns for s in board.values())
        for position, user, value in rank(board):
            ranks.setdefault(user, []).append(position)
            ratios.setdefault(user, []).append(fastest / value.mean_ns)
    standings = [
        Standing(user, len(ranks[user]), statistics.fmean(ranks[user]), statistics.fmean(ratios[user]))
        for user in ranks
    ]
    return sorted(standings, key=lambda s: (s.mean_rank, -s.mean_speed_ratio))
