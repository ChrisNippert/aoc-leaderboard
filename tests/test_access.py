"""Invite-only access keys and anonymous puzzles."""

import re

import pytest
from fastapi.testclient import TestClient

from aoc_leaderboard import cli
from aoc_leaderboard.config import Settings
from aoc_leaderboard.names import Namer, pseudonym
from aoc_leaderboard.models import Puzzle, User
from aoc_leaderboard.web.app import create_app


@pytest.fixture
def settings(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    config.write_text(f'database_url = "sqlite:///{tmp_path}/db.sqlite"\ndata_dir = "data"\n'
                      'cookie_secure = false\nsecret_key = "s"\n')
    monkeypatch.setenv("AOC_LB_CONFIG", str(config))
    return Settings(database_url=f"sqlite:///{tmp_path}/db.sqlite", data_dir=tmp_path / "data",
                    cookie_secure=False, secret_key="s")


def bootstrap_admin(capsys) -> str:
    assert cli.main(["create-user", "chris", "--admin"]) == 0
    return capsys.readouterr().out.strip().splitlines()[-1]


def sign_in(client, key):
    return client.post("/login", data={"key": key, "next": "/admin"}, follow_redirects=False)


def test_anonymous_visitors_are_sent_to_login(settings):
    client = TestClient(create_app(settings))
    r = client.get("/puzzles/1?view=entries", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/puzzles/1%3Fview%3Dentries"
    assert client.post("/submit", data={}).status_code == 401
    # Headers from a would-be proxy are ignored in key mode.
    assert client.get("/", headers={"X-Forwarded-User": "chris"}, follow_redirects=False).status_code == 303


def test_key_login_invite_and_revoke(settings, capsys):
    key = bootstrap_admin(capsys)
    admin = TestClient(create_app(settings))
    assert sign_in(admin, "aoc_wrong").status_code == 401
    r = sign_in(admin, key)
    assert r.status_code == 303 and r.headers["location"] == "/admin"
    assert "(admin)" in admin.get("/").text

    # Invite alice; the key is shown once on the admin page.
    page = admin.post("/admin/users", data={"login": "alice", "display_name": "Alice"}).text
    alice_key = re.search(r"<pre>(aoc_[^<]+)</pre>", page).group(1)
    assert alice_key not in admin.get("/admin").text

    alice = TestClient(create_app(settings))
    sign_in(alice, alice_key)
    assert "Alice" in alice.get("/").text and alice.get("/admin").status_code == 403
    # An open redirect through next= is refused.
    r = alice.post("/login", data={"key": alice_key, "next": "//evil.example"}, follow_redirects=False)
    assert r.headers["location"] == "/"

    # Disabling revokes the key and existing sessions.
    admin.post("/admin/users/2/disabled", data={"disabled": "1"})
    assert alice.get("/", follow_redirects=False).status_code == 303
    assert sign_in(alice, alice_key).status_code == 401

    # Signing out ends the session.
    admin.post("/logout")
    assert admin.get("/", follow_redirects=False).status_code == 303


def test_reset_key_invalidates_old_key(settings, capsys):
    key = bootstrap_admin(capsys)
    assert cli.main(["reset-key", "chris"]) == 0
    new_key = capsys.readouterr().out.strip().splitlines()[-1]
    client = TestClient(create_app(settings))
    assert sign_in(client, key).status_code == 401
    assert sign_in(client, new_key).status_code == 303


def test_namer_hides_others_on_anonymous_puzzles():
    viewer, other, admin = User(id=1, login="me"), User(id=2, login="bob"), User(id=3, login="root", is_admin=True)
    public, secret = Puzzle(id=1, title="1-1"), Puzzle(id=2, title="1-2", anonymous=True)
    name = Namer(viewer, "k")
    assert name(other, public) == "bob"
    hidden = name(other, secret)
    assert hidden != "bob" and hidden == pseudonym("k", "puzzle:2", other)
    assert name(viewer, secret) == "me (you)"
    assert Namer(admin, "k")(other, secret) == "bob"
    # Unlinkable across puzzles and the standings.
    assert pseudonym("k", "puzzle:3", other) != hidden or pseudonym("k", "standings", other) != hidden
    assert Namer(viewer, "k", standings_anonymous=True)(other) == pseudonym("k", "standings", other)
