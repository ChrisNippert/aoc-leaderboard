"""Upload -> queue -> runner -> leaderboard, with a fake bench command."""

import io
import json
import sys
import textwrap
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from aoc_leaderboard import runner
from aoc_leaderboard.config import Settings
from aoc_leaderboard.models import Job, Result, Submission
from aoc_leaderboard.storage import Storage, tar_bytes
from aoc_leaderboard.web.app import create_app

PROG_BENCH = Path(__file__).resolve().parents[2] / "prog-bench"

FAKE_BENCH = textwrap.dedent("""\
    import argparse, json, pathlib, sys
    p = argparse.ArgumentParser()
    for flag in ("--work-dir", "--project", "--prepare", "--run", "--input", "--expected",
                 "--runs", "--warmup", "--fetch"):
        p.add_argument(flag)
    p.add_argument("--local", action="store_true")
    a = p.parse_args()
    project = pathlib.Path(a.project)
    mode = (project / "mode").read_text().strip() if (project / "mode").exists() else "ok"
    if mode == "prepare-fail":
        print("compiling...\\nerror: oops", flush=True)
        print("prepare failed: build script exited 1", file=sys.stderr)
        sys.exit(1)
    results = pathlib.Path(a.work_dir) / "results"
    results.mkdir(parents=True)
    base = int((project / "speed").read_text()) if (project / "speed").exists() else 1000
    status = "wrong_output" if mode == "wrong" else "ok"
    run = lambda i: {"status": "ok", "wall_time_ns": base + i, "rusage": {"user_time_ns": base, "max_rss_kib": 100},
                     "host": {"wall_time_ns": base * 1000}}
    report = {"schema_version": 1, "status": status, "runner_image_id": "sha256:" + "ab" * 32,
              "verification": {"status": status}, "warmup_runs": [],
              "measured_runs": [run(i) for i in range(int(a.runs))] if status == "ok" else [],
              "baseline_runs": [{"status": "ok", "wall_time_ns": 5}]}
    (results / "result.json").write_text(json.dumps(report))
    print(results / "result.json")
""")


@pytest.fixture
def env(tmp_path):
    bench = tmp_path / "fake_bench.py"
    bench.write_text(FAKE_BENCH)
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'db.sqlite'}", data_dir=tmp_path / "data",
        admin_users=("admin",), prog_bench_dir=PROG_BENCH,
        bench_command=f"{sys.executable} {bench}", runs=3, warmup=0,
    )
    app = create_app(settings)
    return settings, app, TestClient(app)


def as_user(login):
    return {"X-Forwarded-User": login}


def add_puzzle(client, day=1, part=1):
    response = client.post("/admin/puzzles", headers=as_user("admin"), data={"day": day, "part": part, "title": "t"},
                           files={"input": ("input.txt", b"1 2 3\n"), "expected": ("expected.txt", b"6\n")})
    assert response.status_code == 200  # followed the redirect to /admin


def project(**files) -> bytes:
    files = {"prepare.sh": b"echo build\n", **{k: v.encode() for k, v in files.items()}}
    return tar_bytes({f"myproj/{name}": data for name, data in files.items()})


def submit(client, login, entry, archive: bytes, name="p.tar.gz", puzzle="1-1"):
    return client.post("/submit", headers=as_user(login), data={"puzzle": puzzle, "entry": entry},
                       files={"archive": (name, archive)}, follow_redirects=False)


def drain(settings, app):
    storage, results, last = Storage(settings.data_dir), [], None
    with app.state.sessionmaker() as session:
        while True:
            result, last = runner.run_once(session, settings, storage, "test-worker", last)
            if result is None:
                return results
            results.append(result.status)


def test_full_flow_versions_dedup_and_board(env):
    settings, app, client = env
    add_puzzle(client)

    r = submit(client, "alice", "fast", project(speed="500"))
    assert r.status_code == 303 and r.headers["location"].startswith("/submissions/1")
    # Same tree again in the same entry: rejected.
    assert submit(client, "alice", "fast", project(speed="500")).status_code == 409
    # New content: version 2.
    assert submit(client, "alice", "fast", project(speed="300")).status_code == 303
    # Same tree under another name: allowed, with a note.
    r = submit(client, "alice", "copy", project(speed="300"))
    assert "same=fast" in r.headers["location"]
    assert submit(client, "bob", "main", project(speed="400")).status_code == 303
    assert submit(client, "bob", "broken", project(mode="prepare-fail")).status_code == 303

    assert sorted(drain(settings, app)) == ["ok", "ok", "ok", "ok", "prepare_failed"]

    with app.state.sessionmaker() as session:
        versions = [s.version for s in session.scalars(select(Submission).order_by(Submission.id))]
        assert versions == [1, 2, 1, 1, 1]
        failed = session.scalar(select(Result).where(Result.status == "prepare_failed"))
        assert failed.failed_stage == "prepare" and "error: oops" in failed.log and failed.report is None
        ok = session.scalar(select(Result).where(Result.status == "ok"))
        assert ok.rootfs_sha256 == "ab" * 32
        assert [s.phase for s in ok.samples] == ["verification", "measured", "measured", "measured", "baseline"]

    board = client.get("/puzzles/1/1", headers=as_user("carol")).text
    assert board.index("alice") < board.index("bob")  # alice's PB (300) beats bob (400)
    entries = client.get("/puzzles/1/1?view=entries", headers=as_user("bob")).text
    assert "copy" in entries and "fast" in entries and "broken" not in entries
    assert "Overall standings" in client.get("/", headers=as_user("bob")).text


def test_source_visibility(env):
    settings, app, client = env
    add_puzzle(client)
    submit(client, "alice", "secret", project(speed="10"))
    drain(settings, app)
    assert "Source is private" in client.get("/submissions/1", headers=as_user("bob")).text
    assert client.get("/submissions/1/source/prepare.sh", headers=as_user("bob")).status_code == 404
    assert client.get("/submissions/1/source/prepare.sh", headers=as_user("alice")).text == "echo build\n"
    assert client.get("/submissions/1/source/prepare.sh", headers=as_user("admin")).status_code == 200
    # Only the owner can flip visibility.
    assert client.post("/entries/1/visibility", headers=as_user("bob"), data={"public": "1"}).status_code == 404
    client.post("/entries/1/visibility", headers=as_user("alice"), data={"public": "1"})
    assert client.get("/submissions/1/source/prepare.sh", headers=as_user("bob")).status_code == 200


def test_upload_validation(env):
    settings, app, client = env
    add_puzzle(client)
    assert "build script" in submit(client, "a", "x", tar_bytes({"main.c": b""})).text
    assert "unsafe path" in submit(client, "a", "x", tar_bytes({"../evil": b"", "prepare.sh": b""})).text
    assert "entry name" in submit(client, "a", "Bad Name!", project()).text
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr("proj/prepare.sh", "echo\n")
        z.writestr("proj/main.zig", "pub fn main() void {}\n")
    assert submit(client, "a", "zipped", buffer.getvalue(), name="p.zip").status_code == 303
    with app.state.sessionmaker() as session:
        assert session.scalar(select(Submission)).language == "Zig"


def test_folder_upload_and_manifest(env):
    settings, app, client = env
    add_puzzle(client)
    files = [("folder", ("proj/prepare.sh", b"echo\n")),
             ("folder", ("proj/Cargo.toml", b"[package]\nname='x'\nversion='0.1.0'\n")),
             ("folder", ("proj/Cargo.lock", b"version = 3\n")),
             ("folder", ("proj/downloads.toml", b'apt = ["libssl-dev"]\n'))]
    r = client.post("/submit", headers=as_user("a"), data={"puzzle": "1-1", "entry": "rs"}, files=files,
                    follow_redirects=False)
    assert r.status_code == 303
    with app.state.sessionmaker() as session:
        sub = session.scalar(select(Submission))
        assert sub.language == "Rust" and sub.manifest == {"cargo": ["."], "apt": ["libssl-dev"]}
    # The runner renders the manifest and passes --fetch.
    with app.state.sessionmaker() as session:
        job = session.scalar(select(Job))
        command = runner.bench_command(settings, job, Path("/w"), Path("/p"), Path("/w/dependencies.toml"))
        assert "--fetch" in command and "--runs" in command
        assert runner.render_manifest(settings, sub.manifest).startswith('cargo = ["."]')


def test_cross_origin_post_blocked(env):
    _, _, client = env
    r = client.post("/submit", headers={**as_user("a"), "Origin": "https://evil.example"}, data={})
    assert r.status_code == 403


def test_non_admin_cannot_add_puzzles(env):
    _, _, client = env
    r = client.post("/admin/puzzles", headers=as_user("mallory"), data={"day": 1, "part": 1})
    assert r.status_code == 403
