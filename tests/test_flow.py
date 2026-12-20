"""Upload -> worker API -> runner (pull over HTTP) -> leaderboard, with a fake bench command."""

import io
import sys
import textwrap
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from aoc_leaderboard import runner, worker_api
from aoc_leaderboard.config import RunnerSettings, Settings
from aoc_leaderboard.models import Job, Result, Submission, Worker
from aoc_leaderboard.storage import tar_bytes
from aoc_leaderboard.web.app import create_app

FAKE_BENCH = textwrap.dedent("""\
    import argparse, hashlib, json, pathlib, sys, tomllib
    p = argparse.ArgumentParser()
    p.add_argument("--recipe", help=argparse.SUPPRESS)
    p.add_argument("--input", action="append", help="repeat for multiple cases")
    p.add_argument("--expected", action="append")
    for flag in ("--work-dir", "--project", "--prepare", "--run",
                 "--runs", "--warmup", "--fetch", "--timeout", "--prepare-timeout"):
        p.add_argument(flag)
    p.add_argument("--local", action="store_true")
    a = p.parse_args()
    recipe_cases = []
    if a.recipe:
        recipe_cases = tomllib.loads(pathlib.Path(a.recipe).read_text())["case"]
        a.input = [case["input"] for case in recipe_cases]
        a.expected = [case["expected"] for case in recipe_cases]
    project = pathlib.Path(a.project)
    mode = (project / "mode").read_text().strip() if (project / "mode").exists() else "ok"
    if mode == "prepare-fail":
        print("compiling...\\nerror: oops", flush=True)
        print("prepare failed: build script exited 1", file=sys.stderr)
        sys.exit(1)
    if a.fetch:
        print("FETCH:" + pathlib.Path(a.fetch).read_text())
    results = pathlib.Path(a.work_dir) / "results"
    results.mkdir(parents=True)
    print("BUILD")
    work = pathlib.Path(a.work_dir)
    cases = []
    for index, (input_path, expected_path) in enumerate(zip(a.input, a.expected, strict=True), 1):
        size = len(pathlib.Path(input_path).read_bytes())
        base = int((project / "speed").read_text()) if (project / "speed").exists() else 1000
        # Optional extra time per input byte, so solutions can differ by input size.
        base += size * int((project / "per_byte").read_text()) if (project / "per_byte").exists() else 0
        if mode == "wrong" or (mode == "wrong-big" and size > 6) or (mode in ("mixed-failure", "wrong-first") and size == 6):
            status = "wrong_output"
        elif mode == "timeout" or (mode in ("timeout-big", "mixed-failure") and size > 6):
            status = "timeout"
        else:
            status = "ok"
        rss = int((project / "memory").read_text()) if (project / "memory").exists() else 100
        run = lambda i: {"status": "ok", "wall_time_ns": base + i, "rusage": {"user_time_ns": base, "max_rss_kib": rss + i % 2},
                         "host": {"wall_time_ns": base * 1000}}
        digest = lambda path: hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()
        report = {"schema_version": 1, "status": status, "argv": sys.argv[1:], "runner_image_id": "sha256:" + "ab" * 32,
                  "input_sha256": digest(input_path), "expected_sha256": digest(expected_path),
                  "verification": {"status": status}, "warmup_runs": [],
                  "measured_runs": [run(i) for i in range(int(a.runs or 0))] if status == "ok" else [],
                  "baseline_runs": [{"status": "ok", "wall_time_ns": 5}],
                  "baseline_host": {"wall_time_ns": 12500000}}
        if recipe_cases:
            recipe = recipe_cases[index - 1]["batch"]
            report.update(timing="recipe", recipe=recipe, batches=[
                {"runs": [run(i) for i in range(recipe[0]["runs"])]}] if status == "ok" else [])
            del report["measured_runs"], report["warmup_runs"]
        directory = results if len(a.input) == 1 else work / "cases" / str(index) / "results"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "result.json"
        path.write_text(json.dumps(report))
        cases.append({"index": index, "report": path.relative_to(work).as_posix(), "status": status})
    if len(cases) > 1:
        (results / "result.json").write_text(json.dumps({"cases": cases}))
    print(results / "result.json")
    sys.exit(int(any(case["status"] != "ok" for case in cases)))
""")

TOKEN = "t0ken"


@pytest.fixture
def env(tmp_path):
    bench = tmp_path / "fake_bench.py"
    bench.write_text(FAKE_BENCH)
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'db.sqlite'}", data_dir=tmp_path / "data",
        admin_users=("admin",), runs=3, warmup=0, worker_tokens={"home": TOKEN}, auth_mode="proxy",
    )
    runner_settings = RunnerSettings(worker="home", token=TOKEN, bench_command=f"{sys.executable} {bench}",
                                     work_dir=tmp_path / "runner" / "work", cache_dir=tmp_path / "runner" / "cache")
    app = create_app(settings)
    api = TestClient(worker_api.create_app(settings))
    return settings, runner_settings, app, TestClient(app), api


def as_user(login):
    return {"X-Forwarded-User": login}


def add_puzzle(client, title="1-1"):
    response = client.post("/admin/puzzles", headers=as_user("admin"), data={"title": title},
                           files={"input": ("input.txt", b"1 2 3\n"), "expected": ("expected.txt", b"6\n")})
    assert response.status_code == 200  # followed the redirect to /admin


def project(**files) -> bytes:
    files = {"prepare.sh": b"echo build\n", **{k: v.encode() for k, v in files.items()}}
    return tar_bytes({f"myproj/{name}": data for name, data in files.items()})


def submit(client, login, entry, archive: bytes, name="p.tar.gz", puzzle="1"):
    return client.post(f"/puzzles/{puzzle}/submit", headers=as_user(login), data={"entry": entry},
                       files={"archive": (name, archive)}, follow_redirects=False)


def drain(runner_settings, api):
    client = runner.Client(runner_settings, http=api)
    outcomes = []
    while (outcome := runner.run_once(runner_settings, client)) is not None:
        outcomes.append(outcome)
    return outcomes


def test_full_flow_versions_dedup_and_board(env):
    settings, rs, app, client, api = env
    add_puzzle(client)

    r = submit(client, "alice", "fast", project(speed="500"))
    assert r.status_code == 303 and r.headers["location"].startswith("/submissions/1")
    assert submit(client, "alice", "fast", project(speed="500")).status_code == 409
    assert submit(client, "alice", "fast", project(speed="300")).status_code == 303
    r = submit(client, "alice", "copy", project(speed="300"))
    assert "same=fast" in r.headers["location"]
    assert submit(client, "bob", "main", project(speed="400")).status_code == 303
    assert submit(client, "bob", "broken", project(mode="prepare-fail")).status_code == 303

    outcomes = drain(rs, api)
    assert sorted(o["status"] for o in outcomes) == ["ok", "ok", "ok", "ok", "prepare_failed"]
    # Round robin: users alternate while both have work.
    with app.state.sessionmaker() as session:
        order = [j.submission.entry.user.login for j in session.scalars(select(Job).order_by(Job.claimed_at))]
        assert order[:4] == ["alice", "bob", "alice", "bob"]
        versions = [s.version for s in session.scalars(select(Submission).order_by(Submission.id))]
        assert versions == [1, 2, 1, 1, 1]
        failed = session.scalar(select(Result).where(Result.status == "prepare_failed"))
        assert failed.failed_stage == "prepare" and "error: oops" in failed.log and failed.report is None
        ok = session.scalar(select(Result).where(Result.status == "ok"))
        assert ok.rootfs_sha256 == "ab" * 32
        assert [s.phase for s in ok.samples] == ["verification", "measured", "measured", "measured", "baseline"]
        assert ok.baseline_host_wall_time_ns == 12_500_000 and ok.samples[-1].host_wall_time_ns is None
        assert failed.baseline_host_wall_time_ns is None
        assert session.scalar(select(Worker)).info["runner_version"] == runner.VERSION
    # Work dirs are cleaned; downloads stay cached by hash.
    detail = client.get("/submissions/1", headers=as_user("alice")).text
    assert '<td colspan="7">Baseline batch</td>' in detail and '<td class="num">12.500 ms</td>' in detail
    assert not any(rs.work_dir.iterdir())
    assert len(list((rs.cache_dir / "inputs").iterdir())) == 2

    board = client.get("/puzzles/1", headers=as_user("carol")).text
    assert board.index("alice") < board.index("bob")
    entries = client.get("/puzzles/1?view=entries", headers=as_user("carol")).text
    assert "copy" in entries and "fast" in entries and "broken" not in entries
    assert "Overall standings" in client.get("/", headers=as_user("carol")).text
    assert "online" in client.get("/admin", headers=as_user("admin")).text


def test_worker_api_auth_and_leases(env):
    settings, rs, app, client, api = env
    add_puzzle(client)
    submit(client, "alice", "x", project())
    assert api.post("/v1/claim", headers={"X-Worker": "home", "Authorization": "Bearer nope"}).status_code == 401
    assert api.post("/v1/claim", headers={"X-Worker": "evil", "Authorization": f"Bearer {TOKEN}"}).status_code == 401
    auth = {"X-Worker": "home", "Authorization": f"Bearer {TOKEN}"}
    job = api.post("/v1/claim", headers=auth).json()
    assert job["runs"] == 3 and job["manifest_toml"] is None
    assert api.get(f"/v1/inputs/{job['input']['id']}/expected", headers=auth).content == b"6\n"
    assert api.get("/v1/blobs/../../etc", headers=auth).status_code == 404
    assert api.post(f"/v1/jobs/{job['job_id']}/heartbeat", headers=auth).status_code == 200
    # Nothing else queued.
    assert api.post("/v1/claim", headers=auth).status_code == 204
    api.post(f"/v1/jobs/{job['job_id']}/result", headers=auth, json={"status": "ok", "report": {"status": "ok"}})
    # Once finished, the job and its inputs are no longer available to the worker.
    assert api.post(f"/v1/jobs/{job['job_id']}/heartbeat", headers=auth).status_code == 409
    assert api.get(f"/v1/inputs/{job['input']['id']}/input", headers=auth).status_code == 403
    assert api.post(f"/v1/jobs/{job['job_id']}/result", headers=auth, json={"status": "ok"}).status_code == 409


def test_worker_claim_waits_for_new_submissions(env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    _, settings, _, client, api = env
    add_puzzle(client)
    auth = {"X-Worker": "home", "Authorization": f"Bearer {TOKEN}"}
    assert api.post("/v1/claim?wait=0.01", headers=auth).status_code == 204
    initial_miss = Event()
    claim = worker_api.claim

    def signal_empty(*args):
        job = claim(*args)
        if job is None:
            initial_miss.set()
        return job

    monkeypatch.setattr(worker_api, "claim", signal_empty)
    worker = runner.Client(settings, http=api)
    with ThreadPoolExecutor(max_workers=1) as threads:
        pending = threads.submit(worker.claim, {"runner_version": "test"}, 5)
        assert initial_miss.wait(3)
        assert not pending.done()
        assert submit(client, "alice", "new", project()).status_code == 303
        assert submit(client, "bob", "other", project()).status_code == 303
        assert pending.result(timeout=5)["job_id"] == 1
    assert worker.claim({})["job_id"] == 2
    assert worker.claim({}) is None


def test_source_visibility(env):
    settings, rs, app, client, api = env
    add_puzzle(client)
    submit(client, "alice", "secret", project(speed="10"))
    drain(rs, api)
    assert "Source is private" in client.get("/submissions/1", headers=as_user("bob")).text
    assert client.get("/submissions/1/source/prepare.sh", headers=as_user("bob")).status_code == 404
    assert client.get("/submissions/1/source/prepare.sh", headers=as_user("alice")).text == "echo build\n"
    assert client.get("/submissions/1/source/prepare.sh", headers=as_user("admin")).status_code == 200
    assert client.post("/entries/1/visibility", headers=as_user("bob"), data={"public": "1"}).status_code == 404
    client.post("/entries/1/visibility", headers=as_user("alice"), data={"public": "1"})
    assert client.get("/submissions/1/source/prepare.sh", headers=as_user("bob")).status_code == 200


def test_upload_validation(env):
    settings, rs, app, client, api = env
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
    settings, rs, app, client, api = env
    add_puzzle(client)
    files = [("folder", ("proj/prepare.sh", b"echo\n")),
             ("folder", ("proj/Cargo.toml", b"[package]\nname='x'\nversion='0.1.0'\n")),
             ("folder", ("proj/Cargo.lock", b"version = 3\n")),
             ("folder", ("proj/downloads.toml", b'apt = ["libssl-dev"]\n'))]
    r = client.post("/submit", headers=as_user("a"), data={"puzzle": "1", "entry": "rs"}, files=files,
                    follow_redirects=False)
    assert r.status_code == 303
    with app.state.sessionmaker() as session:
        sub = session.scalar(select(Submission))
        assert sub.language == "Rust" and sub.manifest == {"cargo": ["."], "apt": ["libssl-dev"]}
    # The API renders the manifest; the runner passes it with --fetch.
    outcome, = drain(rs, api)
    assert 'FETCH:cargo = ["."]' in outcome["log"] and 'apt = ["libssl-dev"]' in outcome["log"]


def test_cross_origin_post_blocked(env):
    _, _, _, client, _ = env
    r = client.post("/submit", headers={**as_user("a"), "Origin": "https://evil.example"}, data={})
    assert r.status_code == 403


def test_non_admin_cannot_add_puzzles(env):
    _, _, _, client, _ = env
    r = client.post("/admin/puzzles", headers=as_user("mallory"), data={"title": "x"})
    assert r.status_code == 403


def test_admin_puzzle_titles(env):
    _, _, app, client, _ = env
    add_puzzle(client, "10-1")
    add_puzzle(client, "2-1")
    admin = as_user("admin")
    assert client.post("/admin/puzzles", headers=admin, data={"title": "2-1"}).status_code == 409
    client.post("/admin/puzzles/2", headers=admin, data={"subtitle": "Gift Shop"})
    page = client.get("/", headers=admin).text
    assert page.index("2-1") < page.index("10-1") and "Gift Shop" in page
    client.post("/admin/puzzles/1", headers=admin, data={"title": "10-2"})
    assert "10-2" in client.get("/puzzles/1", headers=admin).text
    assert client.post("/admin/puzzles/1", headers=admin, data={"title": "2-1"}).status_code == 409


def test_puzzle_description_links(env):
    _, _, _, client, _ = env
    admin = as_user("admin")
    description = 'Read [the puzzle](https://example.com/puzzle?a=1&b=2) <b>first</b>.'
    created = client.post("/admin/puzzles", headers=admin,
                          data={"title": "1-1", "description": description}, follow_redirects=False)
    assert created.status_code == 303
    board = client.get("/puzzles/1", headers=as_user("alice")).text
    assert '<a href="https://example.com/puzzle?a=1&amp;b=2">the puzzle</a>' in board
    assert "&lt;b&gt;first&lt;/b&gt;" in board
    submission_path = "/puzzles/1/submit"
    assert f'href="{submission_path}"' in board
    legacy = client.get("/submit?puzzle=1&entry=first", headers=admin, follow_redirects=False)
    assert legacy.headers["location"] == f"{submission_path}?entry=first"
    form = client.get(legacy.headers["location"], headers=admin).text
    assert f'action="{submission_path}"' in form
    assert 'name="puzzle"' not in form
    assert 'name="entry" value="first"' in form
    assert '<a href="https://example.com/puzzle?a=1&amp;b=2">the puzzle</a>' in form
    error = client.post(submission_path, headers=admin, data={"puzzle": "999", "entry": "first"})
    assert error.status_code == 400
    assert f'action="{submission_path}"' in error.text
    assert "choose a folder, an archive or your project files" in error.text
    client.post(created.headers["location"], headers=admin, data={"description": "[unsafe](javascript:alert)"})
    board = client.get("/puzzles/1", headers=as_user("alice")).text
    assert "[unsafe](javascript:alert)" in board
    assert 'href="javascript:' not in board
    client.post(created.headers["location"], headers=admin, data={"description": ""})
    assert "[unsafe]" not in client.get("/puzzles/1", headers=as_user("alice")).text


def test_edit_input_makes_old_results_stale_until_rerun(env):
    settings, rs, app, client, api = env
    add_puzzle(client)
    submit(client, "alice", "x", project(speed="10"))
    drain(rs, api)
    admin = as_user("admin")
    page = client.get("/admin/puzzles/1", headers=admin).text
    assert "1 2 3" in page and "<code>6</code>" in page
    # Replace only the answer: the old result no longer counts.
    client.post("/admin/puzzles/1", headers=admin, data={"expected_text": "7"})
    assert "measured against an older input" in client.get("/admin/puzzles/1", headers=admin).text
    assert "No scored submissions" in client.get("/puzzles/1", headers=admin).text
    assert "older input" in client.get("/submissions/1", headers=as_user("alice")).text
    # Rerun all: fresh results against the new input count again.
    client.post("/admin/puzzles/1/rerun", headers=admin)
    drain(rs, api)
    assert "alice" in client.get("/puzzles/1", headers=admin).text.split("<table>")[1]

def test_anonymous_puzzle_board(env):
    settings, rs, app, client, api = env
    add_puzzle(client)
    submit(client, "alice", "fast", project(speed="10"))
    submit(client, "bob", "slow", project(speed="20"))
    drain(rs, api)
    client.post("/admin/puzzles/1/anonymous", headers=as_user("admin"), data={"anonymous": "1"})
    board = client.get("/puzzles/1", headers=as_user("bob")).text
    table = board.split("<table>")[1]
    assert "alice" not in table and "bob (you)" in table
    assert "alice" not in client.get("/submissions/1", headers=as_user("bob")).text.split("<main>")[1]
    assert "alice" not in client.get("/entries/1", headers=as_user("bob")).text.split("<main>")[1]
    assert "alice" not in client.get("/", headers=as_user("bob")).text.split("<main>")[1]
    # Admins still see real names.
    assert "alice" in client.get("/puzzles/1", headers=as_user("admin")).text.split("<table>")[1]


def test_submission_toml_extras_and_unknown_keys(env):
    settings, rs, app, client, api = env
    add_puzzle(client)
    toml = 'run = "bin/main"\nlanguage = "C++"\napt = ["libssl-dev"]\n'
    assert submit(client, "a", "cpp", project(**{"submission.toml": toml})).status_code == 303
    with app.state.sessionmaker() as session:
        sub = session.scalar(select(Submission))
        assert sub.manifest == {"apt": ["libssl-dev"]} and sub.run_path == "bin/main" and sub.language == "C++"
    r = submit(client, "a", "typo", project(**{"submission.toml": 'apts = ["x"]\n'}))
    assert r.status_code == 400 and "unknown key" in r.text


def test_prepare_wrapper_builds_in_a_copy(env, tmp_path):
    import subprocess

    src, deps, out = tmp_path / "src", tmp_path / "deps", tmp_path / "out"
    (deps / "deb").mkdir(parents=True)
    out.mkdir()
    src.mkdir()
    (src / "main.c").write_text("source\n")
    (src / "my build.sh").write_text('mkdir -p bin && cp main.c bin/main\n'
                                   'echo "args $# source $SOURCE_DIR deps $DEPS_DIR output $OUTPUT_DIR cwd $PWD"\n')
    script, run = runner.add_prepare_wrapper(src, "my build.sh", "bin/main")
    assert run == ("bin/main", [])
    src.chmod(0o555)  # the source is read-only during preparation
    try:
        result = subprocess.run(["bash", str(src / script), str(src), str(deps), str(out)],
                                capture_output=True, text=True, check=True).stdout
    finally:
        src.chmod(0o755)
    assert result.strip().splitlines()[-1] == f"args 0 source {src} deps {deps} output {out} cwd {out}"
    assert (out / "bin" / "main").read_text() == "source\n" and not (out / script).exists()


def test_compiled_binaries_rejected(env):
    _, _, _, client, _ = env
    add_puzzle(client)
    r = submit(client, "a", "x", project(**{"bin/main": "\x7fELF..."}))
    assert r.status_code == 400 and "bin/main" in r.text and "compiled binaries" in r.text


def test_ignore_patterns(env):
    settings, rs, app, client, api = env
    add_puzzle(client)
    files = {"submission.toml": 'run = "bin/main"\nignore = ["bin/", "main", "*.o", "data/big", "*.toml"]\n',
             "bin/main": "\x7fELF", "bin/main_pt2": "\x7fELF", "main": "\x7fELF", "sub/x.o": "\x7fELF",
             "sub/main.cpp": "int main(){}", "data/big": "x", "data/small": "y", "other.toml": ""}
    assert submit(client, "a", "cpp", project(**files)).status_code == 303
    with app.state.sessionmaker() as session:
        sub = session.scalar(select(Submission))
        assert sub.run_path == "bin/main"
    stored = sorted(name for name, _ in app.state.storage.list_files(sub.tree_hash))
    assert stored == ["data/small", "prepare.sh", "sub/main.cpp", "submission.toml"]
    # Same tree after ignoring = duplicate, even if the ignored files changed.
    files["bin/main"] = "\x7fELF changed"
    assert submit(client, "a", "cpp", project(**files)).status_code == 409
    r = submit(client, "a", "bad", project(**{"submission.toml": 'ignore = "bin"\n'}))
    assert r.status_code == 400 and "ignore must be a list" in r.text


def run_wrapper(tmp_path, files: dict, prepare: str, run: str):
    import subprocess

    src, deps, out = tmp_path / "src", tmp_path / "deps", tmp_path / "out"
    (deps / "deb").mkdir(parents=True)
    out.mkdir()
    src.mkdir()
    for name, text in files.items():
        (src / name).parent.mkdir(parents=True, exist_ok=True)
        (src / name).write_text(text)
    script, target = runner.add_prepare_wrapper(src, prepare, run)
    result = subprocess.run(["bash", str(src / script), str(src), str(deps), str(out)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return out, target, result.stdout


def test_prepare_as_command_and_run_as_command(env, tmp_path):
    import subprocess

    makefile = "main:\n\tmkdir -p bin && printf '#!/bin/sh\\necho \"hi $$1 from $$(basename $$PWD)\"\\n' > bin/main\n"
    prepare = 'test "$#" -eq 0 && test -d "$SOURCE_DIR" && test "$OUTPUT_DIR" = "$PWD" && test -d "$DEPS_DIR/deb" && make main'
    out, target, log = run_wrapper(tmp_path, {"makefile": makefile}, prepare, "./bin/main --fast | cat")
    assert target == (".aoc-run", [])
    (out / "bin" / "main").chmod(0o755)
    # The launcher cds into the project copy and execs the command, wherever it's started from.
    result = subprocess.run([str(out / ".aoc-run")], capture_output=True, text=True, cwd="/")
    assert result.stdout.strip() == "hi --fast from out"


def test_plain_run_path_made_executable(env, tmp_path):
    out, target, _ = run_wrapper(tmp_path, {"run.sh": "echo ok\n", "build.sh": "true\n"}, "build.sh", "run.sh")
    assert target == ("run.sh", []) and (out / "run.sh").stat().st_mode & 0o111


def test_command_helpers():
    from aoc_leaderboard import commands

    assert commands.plain_path("./bin/main") == "bin/main"
    assert commands.plain_path("python3 sol.py") is None
    assert commands.plain_path("../x") is None and commands.plain_path("/bin/x") is None
    assert commands.launcher_script("bin/main") is None
    assert commands.launcher_script("python3 sol.py").endswith("exec python3 sol.py\n")  # on PATH
    assert commands.run_target("./main 4") == ("main", ["4"])
    assert commands.run_target("build/day2 4") == ("build/day2", ["4"])
    assert commands.run_target("./bin/main --depth=4 -v") == ("bin/main", ["--depth=4", "-v"])
    assert commands.run_target("python3 sol.py | cat") == (".aoc-run", [])
    assert commands.run_target("bin/main 'a b'") == (".aoc-run", [])
    assert commands.launcher_script("FOO=1 bin/main").endswith("exec FOO=1 bin/main\n")
    assert "dirname" not in commands.launcher_script("a | b")


def test_upload_prepare_checks(env):
    _, _, app, client, _ = env
    add_puzzle(client)
    nothing = tar_bytes({"p/main.c": b"int main(){}"})
    assert "no build step" in submit(client, "a", "x", nothing).text
    as_command = tar_bytes({"p/main.c": b"int main(){}", "p/submission.toml": b'prepare = "make main"\n'})
    assert submit(client, "a", "cmd", as_command).status_code == 303
    missing = tar_bytes({"p/main.c": b"", "p/submission.toml": b'prepare = "build.sh"\n'})
    assert "not found" in submit(client, "a", "missing", missing).text


def test_delete_own_submissions(env):
    settings, rs, app, client, api = env
    add_puzzle(client)
    submit(client, "alice", "fast", project(speed="10"))
    submit(client, "alice", "fast", project(speed="5"))
    submit(client, "bob", "main", project(speed="20"))
    drain(rs, api)
    # Others can't delete; the owner can, one version at a time.
    assert client.post("/submissions/1/delete", headers=as_user("bob")).status_code == 404
    r = client.post("/submissions/2/delete", headers=as_user("alice"), follow_redirects=False)
    assert r.headers["location"] == "/entries/1"
    board = client.get("/puzzles/1", headers=as_user("carol")).text
    assert "v2" not in board and "v1" in board
    with app.state.sessionmaker() as session:
        assert session.scalar(select(Result).join(Job).where(Job.submission_id == 2)) is None
    # Deleting the entry removes the rest; an unreferenced source blob is removed too.
    tree = None
    with app.state.sessionmaker() as session:
        tree = session.get(Submission, 1).tree_hash
    r = client.post("/entries/1/delete", headers=as_user("alice"), follow_redirects=False)
    assert r.headers["location"] == "/me"
    assert not app.state.storage.blob_path(tree).exists()
    assert "alice" not in client.get("/puzzles/1", headers=as_user("carol")).text.split("<table>")[1]
    # Admins can delete anyone's.
    assert client.post("/entries/2/delete", headers=as_user("admin"), follow_redirects=False).status_code == 303
    assert client.get("/admin/logs", headers=as_user("alice")).status_code == 403
    logs = client.get("/admin/logs", headers=as_user("admin")).text
    bob_events = [row for row in logs.split("<tr>") if "bob / main v1 (#3)" in row]
    assert [action for row in bob_events
            for action in ("Deleted", "Benchmark finished", "Benchmark started", "Submitted")
            if f"<td>{action}</td>" in row] == ["Deleted", "Benchmark finished", "Benchmark started", "Submitted"]
    assert "<td>admin</td>" in bob_events[0]
    assert "<td>home</td>" in bob_events[1] and " · ok</td>" in bob_events[1]


def test_deleting_a_running_job_stops_the_worker(env):
    settings, rs, app, client, api = env
    add_puzzle(client)
    submit(client, "alice", "x", project())
    auth = {"X-Worker": "home", "Authorization": f"Bearer {TOKEN}"}
    job = api.post("/v1/claim", headers=auth).json()
    client.post("/submissions/1/delete", headers=as_user("alice"))
    assert api.post(f"/v1/jobs/{job['job_id']}/heartbeat", headers=auth).status_code == 409
    assert api.post(f"/v1/jobs/{job['job_id']}/result", headers=auth, json={"status": "ok"}).status_code == 409


def test_live_progress(env, monkeypatch):
    from aoc_leaderboard.web import app as web_app
    from aoc_leaderboard.web.app import progress_label, progress_steps

    settings, rs, app, client, api = env
    add_puzzle(client)
    submit(client, "alice", "x", project())
    admin = as_user("admin")
    rerun = "/admin/submissions/1/rerun"
    assert rerun not in client.get("/submissions/1", headers=admin).text
    assert client.post(rerun, headers=admin).status_code == 409
    auth = {"X-Worker": "home", "Authorization": f"Bearer {TOKEN}"}
    job = api.post("/v1/claim", headers=auth).json()
    assert "Picked up" in client.get("/submissions/1", headers=as_user("alice")).text
    api.post(f"/v1/jobs/{job['job_id']}/heartbeat", headers=auth, json={"progress": "measured"})
    page = client.get("/submissions/1", headers=as_user("alice")).text
    assert 'class="current">Warm-up and timed runs' in page
    assert 'hx-sse:connect="/submissions/1/events"' in page
    assert "Warm-up and timed runs" in client.get("/admin", headers=as_user("admin")).text
    assert progress_label("measured 3/10") == "Warm-up and timed runs 3 of 10"
    assert progress_label("prepare") == "Building"
    assert [s for _, s in progress_steps("prepare")][:5] == ["done", "done", "done", "current", "todo"]

    stream_events = web_app.stream_events
    updates = iter((None, "uploading", "failed"))

    async def stream_with_updates(snapshot, interval):
        def advance(previous=None):
            update = next(updates)
            if update is not None:
                with app.state.sessionmaker.begin() as session:
                    row = session.get(Job, job["job_id"])
                    if update == "failed":
                        row.state = update
                    else:
                        row.progress = update
            return snapshot(previous)

        return await stream_events(advance, interval=0)

    with monkeypatch.context() as patched:
        patched.setattr(web_app, "stream_events", stream_with_updates)
        response = client.get("/submissions/1/events", headers=as_user("admin"))
    initial, progress, finished, *_ = response.text.split("\n\n")
    assert '<hx-partial hx-target="#submission-report-content">' in initial
    assert rerun not in initial
    assert progress.startswith('data: <hx-partial hx-target="#submission-progress">')
    assert "Uploading results" in progress and "Worker log" not in progress and "Source" not in progress
    assert "No result yet." in finished
    assert rerun in finished
    assert '<hx-partial hx-target="#submission-report-content">' in finished

    # A connection made after the job finishes still gets the final state.
    response = client.get("/submissions/1/events", headers=as_user("bob"))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no"
    assert "data:     No result yet." in response.text
    assert "Source is private." in response.text
    assert response.text.endswith("event: done\ndata: complete\n\n")
    page = client.get("/submissions/1", headers=as_user("alice")).text
    assert "hx-sse:connect" not in page
    assert 'href="/puzzles/1/submit?entry=x">Submit again</a>' in page
    assert 'href="/puzzles/1/submit">Submit again</a>' in response.text
    assert client.post(rerun, headers=admin, follow_redirects=False).status_code == 303
    assert rerun not in client.get("/submissions/1", headers=admin).text
    assert client.post(rerun, headers=admin).status_code == 409


def test_runner_forwards_bench_progress(tmp_path):
    script = tmp_path / "bench.py"
    script.write_text(
        "import sys, time\n"
        "for step in ['prepare', 'measured 1/2', 'measured 2/2']:\n"
        "    print('bench-progress: ' + step, file=sys.stderr, flush=True); time.sleep(1.2)\n"
        "print('real output')\n")
    seen = []
    code, output = runner.run_bench([sys.executable, str(script)], 30, seen.append, 60)
    assert code == 0 and output.strip() == "real output"
    assert [s for s in seen if s] == ["prepare", "measured 1/2", "measured 2/2"]


def test_missing_run_target_fails_the_build_clearly(env, tmp_path):
    import subprocess

    src, deps, out = tmp_path / "src", tmp_path / "deps", tmp_path / "out"
    (deps / "deb").mkdir(parents=True)
    out.mkdir()
    src.mkdir()
    (src / "main.cpp").write_text("x")
    script, _ = runner.add_prepare_wrapper(src, "cp main.cpp main", "bin/main")
    result = subprocess.run(["bash", str(src / script), str(src), str(deps), str(out)], capture_output=True, text=True)
    assert result.returncode == 1
    assert "run target 'bin/main' does not exist" in result.stdout and "  main" in result.stdout


def test_submit_page_filters_folders(env):
    from aoc_leaderboard.treehash import IGNORED_DIRS

    settings, rs, app, client, api = env
    add_puzzle(client)
    page = client.get("/puzzles/1/submit", headers=as_user("alice")).text
    # The browser drops the same built-in directories the server skips, before uploading.
    assert "const IGNORED_DIRS = new Set(" in page
    assert all(f'"{name}"' in page for name in IGNORED_DIRS)
    assert 'id="folder-summary"' in page and 'id="dropzone"' in page
    assert page.count('type="file"') == 1
    assert 'id="pick-files"' in page and 'id="selected-files"' in page


def test_lone_archive_and_loose_files(env):
    settings, rs, app, client, api = env
    add_puzzle(client)
    # An archive chosen with the generic file picker arrives in the folder field and is still unpacked.
    r = client.post("/submit", headers=as_user("a"), data={"puzzle": "1", "entry": "tar"},
                    files=[("folder", ("p.tar.gz", project()))], follow_redirects=False)
    assert r.status_code == 303, r.text
    # Loose files without any directory are a project too.
    files = [("folder", ("prepare.sh", b"echo\n")), ("folder", ("run", b"#!/bin/sh\necho 1\n"))]
    r = client.post("/submit", headers=as_user("a"), data={"puzzle": "1", "entry": "loose"}, files=files,
                    follow_redirects=False)
    assert r.status_code == 303, r.text
    r = client.post("/submit", headers=as_user("a"), data={"puzzle": "1", "entry": "none"})
    assert "choose a folder, an archive or your project files" in r.text


def test_category_and_language_filters(env):
    import json

    from aoc_leaderboard import boards
    from aoc_leaderboard.models import Submission

    settings, rs, app, client, api = env
    add_puzzle(client)
    bad = project(**{"submission.toml": 'category = "robot"\n'})
    assert "category must be one of" in submit(client, "alice", "x", bad).text
    submit(client, "alice", "x", project(**{"submission.toml": 'category = "ai"\nlanguage = "Rust"\n'}))
    submit(client, "bob", "y", project())
    drain(rs, api)
    with app.state.sessionmaker() as session:
        categories = {s.entry.user.login: (s.category, s.language) for s in session.query(Submission)}
        assert categories["alice"] == ("ai", "Rust") and categories["bob"][0] == "human"
        alice = session.query(Submission).filter_by(category="ai").one()
        assert boards.Filter(language="rust", category="ai").matches(alice)
        assert not boards.Filter(category="human").matches(alice)
        assert not boards.Filter(language="C++").matches(alice)
    page = client.get("/puzzles/1?category=ai&language=Rust", headers=as_user("bob")).text
    assert 'value="ai" selected' in page and "Ranks are among the shown submissions only" in page
    assert page.index('value="human"') < page.index('value="ai-assisted"') < page.index('value="all"')
    assert '<form method="get" class="filters" id="board-filters">' in page
    index = client.get("/?category=human", headers=as_user("bob")).text
    for document in (page, index):
        data = json.loads(document.split('<script id="board-views" type="application/json">')[1].split("</script>")[0])
        fragments = {(language, category, metric): data["fragments"][offset]
                     for language, category, metric, offset in data["states"]}
        rust = fragments["Rust", "ai", "memory"]
        assert "alice" in rust and "bob" not in rust
        human = fragments["", "human", "size"]
        assert "bob" in human and "alice" not in human
        assert "alice" not in fragments[None, None, "time"]
    assert client.get("/?category=nonsense", headers=as_user("bob")).status_code == 200


def test_rank_by_memory(env):
    from aoc_leaderboard import boards
    from aoc_leaderboard.models import Puzzle

    settings, rs, app, client, api = env
    add_puzzle(client)
    submit(client, "alice", "fast", project(speed="1000", memory="9000"))
    submit(client, "bob", "lean", project(speed="5000", memory="2000"))
    drain(rs, api)
    with app.state.sessionmaker() as session:
        puzzle = session.get(Puzzle, 1)
        by_time = [row.submission.entry.user.login for _, row in boards.board(session, puzzle, settings.runs)]
        by_memory = [row.submission.entry.user.login
                     for _, row in boards.board(session, puzzle, settings.runs, metric="memory")]
        assert by_time == ["alice", "bob"] and by_memory == ["bob", "alice"]
        lean = boards.board(session, puzzle, settings.runs, metric="memory")[0][1]
        assert 2000 <= lean.memory.mean_ns <= 2001
        assert [s.user.login for s in boards.standings(session, settings.runs, metric="memory")][0] == "bob"
    page = client.get("/puzzles/1?by=memory", headers=as_user("bob")).text
    assert "Peak RAM" in page and "1.95 MiB" in page
    assert "Memory ratio" in client.get("/?by=memory", headers=as_user("bob")).text
    assert "Speed ratio" in client.get("/?by=bogus", headers=as_user("bob")).text


def test_code_size(env):
    from aoc_leaderboard import boards
    from aoc_leaderboard.models import Puzzle, Submission

    settings, rs, app, client, api = env
    add_puzzle(client)
    assert "matches no file" in submit(client, "alice", "x", project(**{"submission.toml": 'source = ["nope.c"]\n'})).text
    big = "int main() {\n  int a = 1;\n  // note\n  return a + a + a;\n}\n"
    small = "int main() { return 3; }\n"
    # alice is faster but longer; only main.c counts for her thanks to source.
    submit(client, "alice", "long", project(speed="1000", **{"main.c": big, "extra.c": big * 10,
                                                             "submission.toml": 'source = ["main.c"]\n'}))
    submit(client, "bob", "short", project(speed="9000", **{"main.c": small}))
    drain(rs, api)
    with app.state.sessionmaker() as session:
        sizes = {s.entry.name: (s.code_files, s.code_lines, s.code_tokens) for s in session.query(Submission)}
        assert sizes["long"] == (1, 4, 18) and sizes["short"] == (1, 1, 9)
        puzzle = session.get(Puzzle, 1)
        assert [r.submission.entry.name for _, r in boards.board(session, puzzle, settings.runs, metric="size")] \
            == ["short", "long"]
        assert [r.submission.entry.name for _, r in boards.board(session, puzzle, settings.runs)] == ["long", "short"]
    page = client.get("/puzzles/1?by=size", headers=as_user("bob")).text
    assert "Code ▲" in page and "9 tok · 1 lines" in page
    assert "Size ratio" in client.get("/?by=size", headers=as_user("bob")).text


@pytest.mark.parametrize(("path", "initial", "change"), [
    ("/admin", "<h3>Workers</h3>", "Warm-up and timed runs 1 of 3"),
    ("/admin/logs", "<td>Submitted</td>", "<td>Deleted</td>"),
])
def test_admin_stream_updates(env, monkeypatch, path, initial, change):
    from aoc_leaderboard.web import app as web_app

    _, _, app, client, _ = env
    add_puzzle(client)
    submit(client, "alice", "x", project())
    endpoint = f"{path}/events"
    page = client.get(path, headers=as_user("admin")).text
    assert f'hx-sse:connect="{endpoint}"' in page
    assert client.get(endpoint, headers=as_user("alice")).status_code == 403

    # Change the page data between snapshots, then disable the admin so the stream ends.
    checks = iter(("initial", "update", "disabled"))
    current_user = web_app.current_user

    def checked_user(request, session):
        check = next(checks)
        if check == "update":
            if path == "/admin":
                with app.state.sessionmaker.begin() as update:
                    update.scalar(select(Job)).progress = "measured 1/3"
            else:
                response = client.post("/submissions/1/delete", headers=as_user("alice"), follow_redirects=False)
                assert response.status_code == 303
        elif check == "disabled":
            with app.state.sessionmaker.begin() as update:
                update.scalar(select(web_app.User).where(web_app.User.login == "admin")).disabled = True
        return current_user(request, session)

    monkeypatch.setattr(web_app, "current_user", checked_user)
    response = client.get(endpoint, headers=as_user("admin"))
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no"
    frames = response.text.split("\n\n")
    assert initial in frames[0] and change not in frames[0]
    assert change in frames[1]
    if path == "/admin/logs":
        assert initial in frames[1]
    assert 'id="invite"' not in response.text
    assert "event: done" in frames[-2]


def test_rules_page_is_public(env):
    settings, rs, app, client, api = env
    page = client.get("/rules", follow_redirects=False)
    assert page.status_code == 200 and "Fair play" in page.text and "Sign in" in page.text
    assert f"=&nbsp;{settings.runs} times" in page.text
    assert 'href="/rules"' in client.get("/", headers=as_user("alice")).text


def test_inputs_survive_a_moved_data_dir(env):
    from aoc_leaderboard.models import PuzzleInput, Submission

    settings, rs, app, client, api = env
    add_puzzle(client)
    # A database copied from another host still records that host's absolute paths.
    with app.state.sessionmaker() as session:
        for row in session.query(PuzzleInput):
            row.input_path = row.expected_path = "/elsewhere/data/inputs/1/input"
        session.commit()
    assert "No official input" not in client.get("/admin/puzzles/1", headers=as_user("admin")).text
    submit(client, "alice", "x", project())
    drain(rs, api)
    with app.state.sessionmaker() as session:
        assert session.query(Submission).one().jobs[0].result.status == "ok"


def test_admin_deletes_a_user_and_everything_they_made(env):
    from aoc_leaderboard.models import Entry, Job, LoginSession, Submission, User

    settings, rs, app, client, api = env
    add_puzzle(client)
    submit(client, "bob", "x", project(speed="10"))
    submit(client, "alice", "y", project(speed="20"))
    drain(rs, api)
    with app.state.sessionmaker() as session:
        bob = session.query(User).filter_by(login="bob").one().id
        admin = session.query(User).filter_by(login="admin").one().id
    assert client.post(f"/admin/users/{admin}/delete", headers=as_user("admin")).status_code == 400
    assert client.post(f"/admin/users/{bob}/delete", headers=as_user("alice")).status_code in (403, 404)
    r = client.post(f"/admin/users/{bob}/delete", headers=as_user("admin"), follow_redirects=False)
    assert r.status_code == 303
    with app.state.sessionmaker() as session:
        assert session.get(User, bob) is None
        assert session.query(Entry).count() == session.query(Submission).count() == session.query(Job).count() == 1
        assert session.query(LoginSession).filter_by(user_id=bob).count() == 0
    page = client.get("/admin", headers=as_user("admin")).text
    assert "/admin/puzzles/new" in page and 'id="invite"' in page and "/delete" in page


def test_failed_check_run_shows_program_output(env):
    from aoc_leaderboard.models import Result

    settings, rs, app, client, api = env
    add_puzzle(client)
    submit(client, "alice", "x", project(speed="10"))
    drain(rs, api)
    with app.state.sessionmaker() as session:
        result = session.query(Result).one()
        result.status = "wrong_output"
        result.report = {**result.report, "status": "wrong_output",
                         "verification": {"status": "wrong_output", "stdout": "answer 41\n", "stderr": "debug!\n"}}
        result.error = "raw failure detail"
        result.log = "raw worker detail"
        result.samples[0].wall_time_ns = 241_250_000
        session.commit()
    page = client.get("/submissions/1", headers=as_user("alice")).text
    assert "answer 41" in page and "debug!" in page and "Verification errors" in page
    assert "241.250 ms" in page
    assert "answer 41" in client.get("/submissions/1", headers=as_user("admin")).text
    assert "answer 41" not in client.get("/submissions/1", headers=as_user("bob")).text
    admin = as_user("admin")
    edit = "/admin/puzzles/1/inputs/1"
    assert client.post(edit, headers=admin, data={"private": "1"}, follow_redirects=False).status_code == 303
    assert client.post(edit, headers=admin, data={"name": "renamed"}, follow_redirects=False).status_code == 303
    for url in ("/submissions/1", "/submissions/1/events"):
        response = client.get(url, headers=as_user("alice"))
        assert response.headers["cache-control"] == "no-store"
        assert "wrong_output" in response.text and "Program output is hidden" in response.text
        for secret in ("answer 41", "debug!", "raw failure detail", "raw worker detail"):
            assert secret not in response.text
        assert "241.250 ms" not in response.text and "Baseline batch" not in response.text
    admin_page = client.get("/submissions/1", headers=admin).text
    assert "raw worker detail" in admin_page and "241.250 ms" in admin_page
    assert client.post(edit, headers=admin, data={"private": "0"}, follow_redirects=False).status_code == 303
    assert "answer 41" not in client.get("/submissions/1", headers=as_user("alice")).text
    with app.state.sessionmaker() as session:
        assert session.query(Job).count() == 1


def test_private_timed_input_keeps_rank_and_protects_shared_worker_log(env):
    _, rs, app, client, api = env
    add_puzzle(client)
    admin, owner = as_user("admin"), as_user("alice")
    added = client.post("/admin/puzzles/1/inputs", headers=admin, data={"name": "hidden", "private": "1"},
                        files={"input": ("secret.txt", b"hidden fixture"), "expected": ("answer.txt", b"6\n")},
                        follow_redirects=False)
    assert added.status_code == 303
    assert submit(client, "alice", "x", project()).status_code == 303
    assert len(drain(rs, api)) == 1
    with app.state.sessionmaker.begin() as session:
        public, private = session.scalars(select(Job).order_by(Job.id)).all()
        assert private.input.private and private.private_output and public.private_log
        private.result.report = {**private.result.report, "verification": {"status": "ok", "stdout": "hidden fixture"}}
        public.result.log = private.result.log = "shared log with hidden fixture"

    board = client.get("/puzzles/1", headers=owner).text
    assert "×1.000" in board and 'href="/submissions/1"' in board
    page = client.get("/submissions/1", headers=owner).text
    assert "1.001 µs" in page and "hidden fixture" not in page
    assert "hidden fixture" in client.get("/submissions/1", headers=admin).text

    with app.state.sessionmaker.begin() as session:
        private = session.get(Job, 2)
        private.result.status = "timeout"
        private.result.samples[0].wall_time_ns = 412_345_000
    page = client.get("/submissions/1", headers=owner).text
    assert "timeout" in page and "1.001 µs" in page and "412.345 ms" not in page

    # Removing the private input removes its result, but the public result still has the shared log.
    assert client.post("/admin/puzzles/1/inputs/2/delete", headers=admin, follow_redirects=False).status_code == 303
    assert "shared log" not in client.get("/submissions/1", headers=owner).text


def add_input(client, name, data: bytes, answer: bytes = b"6\n", kind="official", puzzle=1):
    r = client.post(f"/admin/puzzles/{puzzle}/inputs", headers=as_user("admin"),
                    data={"name": name, "kind": kind, "note": f"{name} note"},
                    files={"input": ("in.txt", data), "expected": ("ans.txt", answer)}, follow_redirects=False)
    assert r.status_code == 303, r.text


def test_submission_shows_each_visible_verification_failure(env):
    _, rs, app, client, api = env
    add_puzzle(client)
    add_input(client, "second", b"second fixture")
    add_input(client, "private case", b"private fixture")
    admin, owner, visitor = as_user("admin"), as_user("alice"), as_user("bob")
    assert client.post("/admin/puzzles/1/inputs/3", headers=admin, data={"private": "1"},
                       follow_redirects=False).status_code == 303
    assert submit(client, "alice", "x", project(mode="wrong")).status_code == 303
    drain(rs, api)
    with app.state.sessionmaker.begin() as session:
        for job, output in zip(session.scalars(select(Job).order_by(Job.id)),
                               ("first answer", "second answer", "hidden answer"), strict=True):
            job.result.report = {**job.result.report, "verification": {"status": "wrong_output", "stdout": output}}

    for route in ("/submissions/1", "/submissions/1/events"):
        page = client.get(route, headers=owner).text
        assert "first answer" in page and "second answer" in page
        assert "hidden answer" not in page
    assert "hidden answer" in client.get("/submissions/1", headers=admin).text
    assert "second answer" not in client.get("/submissions/1", headers=visitor).text
    assert client.post("/entries/1/visibility", headers=owner, data={"public": "1"},
                       follow_redirects=False).status_code == 303
    shared = client.get("/submissions/1", headers=visitor).text
    assert "first answer" in shared and "second answer" in shared and "hidden answer" not in shared


def test_several_inputs_rank_by_geometric_mean_with_tabs(env):
    from aoc_leaderboard import boards
    from aoc_leaderboard.models import Puzzle

    settings, rs, app, client, api = env
    add_puzzle(client)
    # alice is quick to start but slow per byte; bob the other way round.
    submit(client, "alice", "a", project(speed="100", per_byte="10"))
    submit(client, "bob", "b", project(speed="1000", per_byte="1"))
    drain(rs, api)
    add_input(client, "large", b"1 2 3\n" * 100)  # queues every existing version on it
    drain(rs, api)
    with app.state.sessionmaker() as session:
        puzzle = session.get(Puzzle, 1)
        small, large = puzzle.timed_inputs
        overall = boards.board(session, puzzle, settings.runs)
        assert [row.user for _, row in overall] == ["alice", "bob"]
        # alice: sqrt(1 * 6101/1601) ≈ 1.95; bob: sqrt(1007/161 * 1) ≈ 2.50 (means include the +i jitter)
        assert overall[0][1].multi and 1.9 < overall[0][1].score.mean_ns < 2.0
        assert 2.4 < overall[1][1].score.mean_ns < 2.6
        assert [row.user for _, row in boards.board(session, puzzle, settings.runs, input_id=small.id)] == ["alice", "bob"]
        assert [row.user for _, row in boards.board(session, puzzle, settings.runs, input_id=large.id)] == ["bob", "alice"]
    page = client.get("/puzzles/1", headers=as_user("bob")).text
    assert "Overall" in page and "×1.9" in page and "large note" in page and "large" in page
    assert 'type="radio" id="filter-input-overall" name="input" value="0" checked' in page
    assert '<div data-input-panel="0">' in page
    assert f'<div data-input-panel="{large.id}" hidden>' in page
    tab = client.get(f"/puzzles/1?input={large.id}", headers=as_user("bob")).text
    assert f'type="radio" id="filter-input-{large.id}" name="input" value="{large.id}" checked' in tab
    assert 'id="filter-input-overall" name="input" value="0" checked' not in tab
    assert f'<div data-input-panel="{large.id}">' in tab
    assert '<div data-input-panel="0" hidden>' in tab
    assert "×" not in tab.split("<table>")[1].split("</table>")[0]
    overall = client.get("/puzzles/1?input=0&by=memory", headers=as_user("bob")).text
    assert 'id="filter-input-overall" name="input" value="0" checked' in overall
    assert 'value="memory" selected' in overall
    detail = client.get("/submissions/1", headers=as_user("alice")).text
    assert "overall" in detail and "large" in detail


def test_puzzle_board_shows_completed_timings_for_timeouts(env):
    from aoc_leaderboard.models import Puzzle

    _, rs, app, client, api = env
    add_puzzle(client)
    add_input(client, "large", b"1 2 3\n" * 10)
    add_input(client, "edge", b"1 2 3\n" * 3, kind="generality")
    for user, entry, mode in (
        ("alice", "complete-case", "ok"), ("bob", "partial-case", "timeout-big"),
        ("carol", "incorrect-case", "wrong-big"), ("dan", "no-timings-case", "timeout"),
        ("eve", "mixed-case", "mixed-failure"),
    ):
        assert submit(client, user, entry, project(mode=mode)).status_code == 303
    drain(rs, api)
    viewer = as_user("alice")
    page = client.get("/puzzles/1", headers=viewer).text
    ranked, partial = page.split("<h3>Submissions with timeouts</h3>", 1)
    assert "complete-case" in ranked and "partial-case" not in ranked
    assert "partial-case" in partial and "1.001 µs" in partial and "large, edge" in partial
    assert "incorrect-case" not in page and "mixed-case" not in page and "no-timings-case" not in page
    assert "partial-case" not in client.get("/", headers=viewer).text
    with app.state.sessionmaker() as session:
        large = session.get(Puzzle, 1).timed_inputs[1].id
    tab = client.get(f"/puzzles/1?input={large}&view=entries&by=memory", headers=viewer).text
    assert 'large (peak RAM)' in tab and '<td class="num">Timeout</td>' in tab
    filtered = client.get("/puzzles/1?language=Rust", headers=viewer).text
    assert "partial-case" not in filtered.split('<script id="board-views"', 1)[0]


def test_runner_builds_once_for_compatible_inputs_and_keeps_case_results(env):
    _, rs, app, client, api = env
    add_puzzle(client)
    add_input(client, "large", b"1 2 3\n" * 10)
    add_input(client, "edge", b"1 2 3\n" * 3, kind="generality")
    assert submit(client, "alice", "x", project(mode="wrong-first")).status_code == 303

    assert len(drain(rs, api)) == 2  # one timed invocation, one check-only invocation
    with app.state.sessionmaker() as session:
        first, second, check = session.scalars(select(Job).order_by(Job.id)).all()
        assert [job.result.status for job in (first, second, check)] == ["wrong_output", "ok", "ok"]
        assert first.claimed_at == second.claimed_at
        timed_args = first.result.report["argv"]
        assert timed_args == second.result.report["argv"]
        assert timed_args.count("--input") == timed_args.count("--expected") == 2
        assert timed_args[timed_args.index("--runs") + 1] == "3"
        assert first.result.log.count("BUILD") == second.result.log.count("BUILD") == 1
        check_args = check.result.report["argv"]
        assert check_args.count("--input") == 1
        assert check_args[check_args.index("--runs") + 1] == "1"
        for job in (first, second, check):
            assert job.result.report["input_sha256"] == job.input.input_sha256
            assert job.result.report["expected_sha256"] == job.input.expected_sha256


def test_admin_can_reorder_inputs_without_rerunning(env):
    from aoc_leaderboard.models import Puzzle

    _, rs, app, client, api = env
    add_puzzle(client)
    add_input(client, "large", b"1 2 3\n" * 10)
    submit(client, "alice", "x", project())
    drain(rs, api)
    with app.state.sessionmaker.begin() as session:
        small, large = session.get(Puzzle, 1).inputs
        small.position = large.position = None  # older inputs may lack an explicit position
        small_id, large_id = small.id, large.id
        results = session.scalars(select(Result.id).order_by(Result.id)).all()

    admin, viewer = as_user("admin"), as_user("alice")
    move = f"/admin/puzzles/1/inputs/{large_id}/move"
    assert client.post(move, headers=viewer, data={"direction": "up"}).status_code == 403
    page = client.get("/admin/puzzles/1", headers=admin).text
    assert 'aria-label="Move large up">↑</button>' in page and 'aria-label="Move large down"' not in page
    assert page.index('aria-label="Move large up"') < page.index("<h4>large")
    assert 'value="down" aria-label="Move input down">↓</button>' in page
    response = client.post(move, headers=admin, data={"direction": "up"}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == f"/admin/puzzles/1#input-{large_id}"
    assert client.post(move, headers=admin, data={"direction": "up"}, follow_redirects=False).status_code == 303
    with app.state.sessionmaker() as session:
        puzzle = session.get(Puzzle, 1)
        assert [(row.id, row.position) for row in puzzle.inputs] == [(large_id, 0), (small_id, 1)]
        assert session.scalars(select(Result.id).order_by(Result.id)).all() == results
        assert session.query(Job).count() == 2
    board = client.get("/puzzles/1", headers=viewer).text
    assert board.index(f'id="filter-input-{large_id}"') < board.index(f'id="filter-input-{small_id}"')

    submit(client, "alice", "y", project(speed="500"))
    # Order changes also apply to compatible jobs already queued for a batch.
    client.post(move, headers=admin, data={"direction": "down"}, follow_redirects=False)
    auth = {"X-Worker": "home", "Authorization": f"Bearer {TOKEN}"}
    batch = api.post("/v1/claim", headers=auth, json={"multi_input": True}).json()
    assert [case["input"]["id"] for case in batch["cases"]] == [small_id, large_id]


def test_recipe_combines_timed_and_check_only_inputs_and_excludes_warmups(env):
    _, rs, app, client, api = env
    bench = Path(rs.bench_command.split()[-1])
    bench.write_text(FAKE_BENCH.replace('help=argparse.SUPPRESS', 'help="benchmark recipe"'))
    add_puzzle(client)
    add_input(client, "edge", b"1 2 3\n" * 3, kind="generality")
    assert client.post("/admin/puzzles/1", headers=as_user("admin"), data={"runs": "2", "warmup": "1"},
                       follow_redirects=False).status_code == 303
    assert submit(client, "alice", "recipe-case", project()).status_code == 303
    assert len(drain(rs, api)) == 1
    with app.state.sessionmaker() as session:
        timed, check = session.scalars(select(Job).order_by(Job.id)).all()
        assert timed.result.report["recipe"] == [{"runs": 3}]
        assert check.result.report["recipe"] == [{"runs": 1}]
        assert [(s.phase, s.wall_time_ns) for s in timed.result.samples if s.phase in ("warmup", "measured")] == [
            ("warmup", 1000), ("measured", 1001), ("measured", 1002)]
        assert [s.phase for s in check.result.samples].count("warmup") == 0
    assert "recipe-case" in client.get("/puzzles/1", headers=as_user("alice")).text


def test_check_only_input_must_pass_and_is_run_once(env):
    from aoc_leaderboard import boards
    from aoc_leaderboard.models import Job, Puzzle

    settings, rs, app, client, api = env
    add_puzzle(client)
    add_input(client, "edge", b"1 2 3\n" * 3, kind="generality")
    submit(client, "alice", "good", project())
    submit(client, "bob", "general-fail", project(mode="wrong-big"))
    drain(rs, api)
    with app.state.sessionmaker() as session:
        puzzle = session.get(Puzzle, 1)
        assert [row.user for _, row in boards.board(session, puzzle, settings.runs)] == ["alice"]
        check = session.query(Job).filter_by(kind="generality").first()
        argv = check.result.report["argv"]
        assert argv[argv.index("--runs") + 1] == "1" and argv[argv.index("--warmup") + 1] == "0"
    page = client.get("/submissions/2", headers=as_user("bob")).text
    assert "wrong_output" in page and "on input edge" in page


def test_puzzle_limits_reach_the_worker(env):
    from aoc_leaderboard.models import Job, Submission

    settings, rs, app, client, api = env
    add_puzzle(client)
    r = client.post("/admin/puzzles/1", headers=as_user("admin"), follow_redirects=False,
                    data={"runs": "4", "warmup": "1", "timeout_seconds": "2.5", "build_timeout_seconds": "900"})
    assert r.status_code == 303
    assert client.post("/admin/puzzles/1", headers=as_user("admin"),
                       data={"runs": "90", "warmup": "20", "timeout_seconds": "", "build_timeout_seconds": ""}).status_code == 400
    submit(client, "alice", "x", project())
    drain(rs, api)
    with app.state.sessionmaker() as session:
        argv = session.query(Job).one().result.report["argv"]
        options = dict(zip(argv[::2], argv[1::2]))
        assert options["--runs"] == "4" and options["--warmup"] == "1"
        assert options["--timeout"] == "2.5" and options["--prepare-timeout"] == "900"
        assert session.query(Submission).one()  # scored with 4 runs:
    page = client.get("/puzzles/1", headers=as_user("bob")).text
    assert "then 4 timed runs" in page and "Time limit 2.5 s" in page and "build limit 900 s" in page
    assert "alice" in page


def test_create_puzzle_rename_and_delete_input(env):
    from aoc_leaderboard.models import Job, Puzzle, PuzzleInput

    settings, rs, app, client, api = env
    page = client.get("/admin/puzzles/new", headers=as_user("admin")).text
    assert 'name="build_timeout_seconds"' in page and 'name="input_name"' in page
    r = client.post("/admin/puzzles", headers=as_user("admin"), follow_redirects=False,
                    data={"title": "2-1", "input_name": "small", "runs": "5", "warmup": "", "timeout_seconds": "",
                          "build_timeout_seconds": ""},
                    files={"input": ("in.txt", b"1 2 3\n"), "expected": ("ans.txt", b"6\n")})
    assert r.status_code == 303
    add_input(client, "large", b"1 2 3\n" * 10)
    submit(client, "alice", "x", project())
    drain(rs, api)
    with app.state.sessionmaker() as session:
        puzzle = session.get(Puzzle, 1)
        assert puzzle.runs == 5 and puzzle.warmup is None and [i.label for i in puzzle.inputs] == ["small", "large"]
        original = puzzle.inputs[1]
        large = original.id
        digests = (original.input_sha256, original.expected_sha256)
        results = session.execute(select(Job.id, Result.id).join(Result).order_by(Job.id)).all()
        assert len(results) == 2
    page = client.get("/admin/puzzles/1", headers=as_user("admin")).text
    assert "<summary>Rename input</summary>" in page and "Save name" in page
    rename = client.post(f"/admin/puzzles/1/inputs/{large}", headers=as_user("admin"),
                         data={"name": "large sample"}, follow_redirects=False)
    assert rename.status_code == 303
    with app.state.sessionmaker() as session:
        renamed = session.get(PuzzleInput, large)
        assert renamed.label == "large sample"
        assert (renamed.input_sha256, renamed.expected_sha256) == digests
        assert session.query(Job).count() == 2
        assert session.execute(select(Job.id, Result.id).join(Result).order_by(Job.id)).all() == results
    board = client.get(f"/puzzles/1?input={large}", headers=as_user("bob")).text
    assert "large sample" in board and "alice" in board
    r = client.post(f"/admin/puzzles/1/inputs/{large}/delete", headers=as_user("admin"), follow_redirects=False)
    assert r.status_code == 303
    with app.state.sessionmaker() as session:
        assert session.get(PuzzleInput, large) is None and session.query(Job).count() == 1
    assert "alice" in client.get("/puzzles/1", headers=as_user("bob")).text  # still ranked on the input left


def test_my_entries_lists_completed_failed_and_queued_versions(env):
    _, rs, _, client, api = env
    add_puzzle(client)
    assert submit(client, "alice", "solution", project()).status_code == 303
    assert submit(client, "alice", "solution", project(mode="prepare-fail")).status_code == 303
    assert submit(client, "alice", "solution", project(mode="wrong")).status_code == 303
    drain(rs, api)
    assert submit(client, "alice", "solution", project(speed="200")).status_code == 303
    assert submit(client, "alice", "solution", project(speed="300")).status_code == 303
    auth = {"X-Worker": "home", "Authorization": f"Bearer {TOKEN}"}
    assert api.post("/v1/claim", headers=auth).json()["job_id"] == 4
    assert submit(client, "bob", "other", project()).status_code == 303

    page = client.get("/me", headers=as_user("alice")).text
    for version, label in enumerate(("Completed", "Failed", "Failed (wrong output)", "Running", "Queued"), 1):
        row = page.split(f'href="/submissions/{version}">v{version}</a>', 1)[1].split("</div>", 1)[0]
        assert label in row
    assert "/submissions/6" not in page


def test_profiles_are_private_until_made_public(env):
    settings, rs, app, client, api = env
    add_puzzle(client)
    submit(client, "alice", "fast", project(speed="10"))
    submit(client, "alice", "fast", project(speed="5"))
    submit(client, "bob", "slow", project(speed="20"))
    drain(rs, api)
    assert client.get("/users/alice", headers=as_user("bob")).status_code == 404
    own = client.get("/users/alice", headers=as_user("alice")).text
    assert "make public" in own and "Personal bests" in own and "1.83× faster" in own
    assert "first place" in own and "Python" not in own
    assert client.get("/users/alice", headers=as_user("admin")).status_code == 200
    board = client.get("/puzzles/1", headers=as_user("bob")).text
    assert 'href="/users/alice"' not in board and 'href="/users/bob"' in board  # bob sees his own link
    client.post("/me/profile", headers=as_user("alice"), data={"public": "1"})
    assert client.get("/users/alice", headers=as_user("bob")).status_code == 200
    assert 'href="/users/alice"' in client.get("/puzzles/1", headers=as_user("bob")).text


def test_public_profiles_skip_anonymous_puzzles(env):
    settings, rs, app, client, api = env
    add_puzzle(client)
    add_puzzle(client, "secret")
    client.post("/admin/puzzles/2/anonymous", headers=as_user("admin"), data={"anonymous": "1"})
    submit(client, "alice", "x", project())
    submit(client, "alice", "y", project(speed="7"), puzzle="2")
    drain(rs, api)
    client.post("/me/profile", headers=as_user("alice"), data={"public": "1"})
    public = client.get("/users/alice", headers=as_user("bob")).text
    assert "secret" not in public and "1-1" in public
    assert "secret" in client.get("/users/alice", headers=as_user("alice")).text
    board = client.get("/puzzles/2", headers=as_user("bob")).text
    assert 'href="/users/alice"' not in board


def test_boards_default_to_human_entries(env):
    settings, rs, app, client, api = env
    add_puzzle(client)
    submit(client, "alice", "bot", project(**{"submission.toml": 'category = "ai"\n', "speed": "5"}))
    submit(client, "bob", "hand", project(speed="50"))
    drain(rs, api)
    default = client.get("/puzzles/1", headers=as_user("bob")).text
    assert ">bob<" in default and ">alice<" not in default and 'value="human" selected' in default
    everyone = client.get("/puzzles/1?category=all", headers=as_user("bob")).text
    assert ">alice<" in everyone and 'value="all" selected' in everyone and "category=all" in everyone
    assert ">alice<" in client.get("/puzzles/1?category=ai", headers=as_user("bob")).text


def test_filters_stay_on_the_board_in_the_url(env):
    _, _, _, client, _ = env
    add_puzzle(client)
    add_puzzle(client, "1-2")
    client.cookies.set("board_filters", "category=all&by=memory")
    viewer = as_user("bob")
    filtered = client.get("/puzzles/1?category=all&by=memory", headers=viewer, follow_redirects=False)
    assert filtered.status_code == 200
    assert 'value="all" selected' in filtered.text and 'value="memory" selected' in filtered.text
    assert 'href="?view=entries&amp;category=all&amp;by=memory"' in filtered.text
    assert "board_filters" not in filtered.headers.get("set-cookie", "")
    for path in ("/", "/puzzles/2", "/puzzles/2?view=entries"):
        page = client.get(path, headers=viewer, follow_redirects=False)
        assert page.status_code == 200
        assert 'value="human" selected' in page.text and 'value="time" selected' in page.text
    index = client.get("/?category=all&by=memory", headers=viewer).text
    assert 'href="/puzzles/1">1-1</a>' in index
    assert 'href="/puzzles/2">1-2</a>' in index
