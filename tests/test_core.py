import os

import pytest
from fastapi.testclient import TestClient

from aoc_leaderboard.config import Settings
from aoc_leaderboard.db import init_db, make_engine
from aoc_leaderboard.models import Entry, Job, Puzzle, PuzzleInput, Submission, User
from aoc_leaderboard.scheduler import claim, pick_next, release_held
from aoc_leaderboard.scoring import Score, overall, rank, score, tied
from aoc_leaderboard.treehash import tree_hash
from aoc_leaderboard.web.app import create_app


# --- scoring ---

def test_score_mean_and_sample_stdev():
    s = score([100, 200, 300])
    assert s.mean_ns == 200 and s.stdev_ns == 100 and s.n == 3


def test_tie_rule_uses_absolute_difference():
    a, b = Score(100, 10, 10), Score(110, 10, 10)
    assert tied(a, b) and tied(b, a)
    assert not tied(Score(100, 2, 10), Score(110, 2, 10))


def test_rank_chains_adjacent_ties():
    ranked = rank({"a": Score(100, 10, 10), "b": Score(108, 10, 10), "c": Score(116, 10, 10), "d": Score(500, 1, 10)})
    assert [(r, k) for r, k, _ in ranked] == [(1, "a"), (1, "b"), (1, "c"), (4, "d")]


def test_overall_mean_rank_and_speed_ratio():
    boards = {
        (1, 1): {"alice": Score(100, 0, 10), "bob": Score(200, 0, 10)},
        (1, 2): {"alice": Score(400, 0, 10), "bob": Score(100, 0, 10)},
        (2, 1): {"alice": Score(50, 0, 10)},
    }
    by_user = {s.user: s for s in overall(boards)}
    assert by_user["alice"].problems == 3
    assert by_user["alice"].mean_rank == pytest.approx(4 / 3)
    assert by_user["alice"].mean_speed_ratio == pytest.approx((1 + 0.25 + 1) / 3)
    assert by_user["bob"].mean_rank == 1.5 and by_user["bob"].mean_speed_ratio == pytest.approx(0.75)


# --- scheduling ---

def test_pick_next_round_robin():
    queued = [(1, 10), (2, 10), (3, 10), (4, 20), (5, 30)]
    assert pick_next(queued, None) == 1
    assert pick_next(queued, 10) == 4
    assert pick_next(queued, 20) == 5
    assert pick_next(queued, 30) == 1  # wraps
    assert pick_next([], None) is None


@pytest.fixture
def session():
    maker = init_db(make_engine("sqlite://"))
    with maker() as s:
        yield s


def make_jobs(session, counts: dict[str, int], state="queued"):
    puzzle = Puzzle(title="1-1")
    pin = PuzzleInput(puzzle=puzzle, kind="official", input_path="i", expected_path="e")
    session.add_all([puzzle, pin])
    users = {}
    for login, count in counts.items():
        user = User(login=login)
        entry = Entry(user=user, puzzle=puzzle, name="main")
        for version in range(1, count + 1):
            sub = Submission(entry=entry, version=version, tree_hash=f"{login}{version}")
            session.add(Job(submission=sub, input=pin, state=state))
        users[login] = user
    session.commit()
    return users


def test_claim_alternates_between_users(session):
    make_jobs(session, {"heavy": 3, "light": 1})
    order, last = [], None
    while (job := claim(session, "w1", 60, last)) is not None:
        last = job.submission.entry.user_id
        order.append(job.submission.entry.user.login)
    assert order == ["heavy", "light", "heavy", "heavy"]
    assert all(j.state == "running" and j.worker == "w1" for j in session.query(Job))


def test_release_held_respects_cap(session):
    make_jobs(session, {"a": 5}, state="held")
    release_held(session, max_queued_per_user=2)
    assert sorted(j.state for j in session.query(Job)) == ["held"] * 3 + ["queued"] * 2


# --- tree hash ---

def test_tree_hash_ignores_build_dirs_and_tracks_exec_bit(tmp_path):
    (tmp_path / "prepare.sh").write_text("echo hi\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.rs").write_text("fn main() {}\n")
    first = tree_hash(tmp_path)
    (tmp_path / "target").mkdir()
    (tmp_path / "target" / "junk").write_text("x")
    assert tree_hash(tmp_path) == first
    os.chmod(tmp_path / "prepare.sh", 0o755)
    assert tree_hash(tmp_path) != first


def test_tree_hash_rejects_symlinks(tmp_path):
    (tmp_path / "a").write_text("x")
    (tmp_path / "link").symlink_to(tmp_path / "a")
    with pytest.raises(ValueError, match="symlinks"):
        tree_hash(tmp_path)


# --- auth ---

def client(**overrides):
    return TestClient(create_app(Settings(database_url="sqlite://", auth_mode="proxy", **overrides)))


def test_requires_identity_header():
    assert client().get("/").status_code == 401


def test_proxy_identity_creates_user_and_admin_flag():
    c = client(admin_users=("organizer",))
    response = c.get("/", headers={"X-Forwarded-User": "organizer"})
    assert response.status_code == 200 and "(admin)" in response.text
    response = c.get("/", headers={"X-Forwarded-User": "someone"})
    assert response.status_code == 200 and "(admin)" not in response.text


def test_proxy_secret_enforced():
    c = client(proxy_secret="s3cret")
    assert c.get("/", headers={"X-Forwarded-User": "u"}).status_code == 403
    assert c.get("/", headers={"X-Forwarded-User": "u", "X-Proxy-Secret": "s3cret"}).status_code == 200


def test_rejects_malformed_login():
    assert client().get("/", headers={"X-Forwarded-User": "../etc"}).status_code == 401


def test_claim_cursor_survives_restart(session):
    make_jobs(session, {"heavy": 3, "light": 1})
    first = claim(session, "w1", 60)  # no explicit cursor: derived from the last claimed job
    second = claim(session, "w1", 60)
    assert first.submission.entry.user.login == "heavy"
    assert second.submission.entry.user.login == "light"


def test_expired_lease_requeues_then_fails(session):
    from datetime import timedelta

    from aoc_leaderboard.scheduler import MAX_ATTEMPTS, expire_leases, extend_lease, now

    make_jobs(session, {"a": 1})
    for attempt in range(1, MAX_ATTEMPTS + 1):
        job = claim(session, "w1", 60)
        assert job.attempts == attempt
        assert extend_lease(session, job.id, "w1", 60) and not extend_lease(session, job.id, "w2", 60)
        job.lease_expires_at = now() - timedelta(seconds=1)
        session.commit()
        assert expire_leases(session) == [job.id]
    assert job.state == "failed"


def test_puzzle_natural_sort():
    titles = ["10-1", "2-2", "2-1", "1-1", "bonus"]
    assert [t for t in sorted(titles, key=lambda t: Puzzle(title=t).sort_key)] == ["1-1", "2-1", "2-2", "10-1", "bonus"]


def test_add_missing_columns(tmp_path):
    import sqlite3

    from aoc_leaderboard.db import add_missing_columns

    path = tmp_path / "old.db"
    engine = make_engine(f"sqlite:///{path}")
    init_db(engine)
    connection = sqlite3.connect(path)
    connection.execute("ALTER TABLE jobs DROP COLUMN progress")
    connection.execute("ALTER TABLE jobs DROP COLUMN attempts")
    connection.commit()
    connection.close()
    assert sorted(add_missing_columns(make_engine(f"sqlite:///{path}"))) == ["jobs.attempts", "jobs.progress"]
    assert add_missing_columns(make_engine(f"sqlite:///{path}")) == []
