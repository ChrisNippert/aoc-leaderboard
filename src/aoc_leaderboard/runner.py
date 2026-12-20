"""Benchmark worker: pull jobs from the worker API, run prog-bench, push the raw report back.

The worker only makes outbound requests, so it can sit behind NAT and reach the cloud host
through an SSH tunnel. It keeps no database; downloads are cached by content hash.

Run with: AOC_RUNNER_CONFIG=runner.toml uv run python -m aoc_leaderboard.runner
"""

import argparse
import functools
import hashlib
import json
import logging
import re
import shlex
import shutil
import subprocess
import tarfile
import threading
import time
from pathlib import Path

import httpx

from . import commands
from .config import RunnerSettings, load_runner_settings

log = logging.getLogger("aoc_leaderboard.runner")
STAGE_FAILURE = re.compile(r"^(setup|fetch|prepare|benchmark) failed: (.*)$", re.MULTILINE)
LOG_LIMIT = 256 * 1024
VERSION = "1"


class LeaseLost(Exception):
    pass


class Client:
    def __init__(self, settings: RunnerSettings, http: httpx.Client | None = None):
        self.http = http or httpx.Client(base_url=settings.api_url, timeout=60)
        self.http.headers.update({"Authorization": f"Bearer {settings.token}", "X-Worker": settings.worker})

    def claim(self, info: dict, wait: float = 0) -> dict | None:
        response = self.http.post("/v1/claim", params={"wait": wait} if wait else None, json=info)
        response.raise_for_status()
        return None if response.status_code == 204 else response.json()

    def download(self, url: str, destination: Path, sha256: str | None = None) -> None:
        temporary = destination.with_suffix(".part")
        digest = hashlib.sha256()
        with self.http.stream("GET", url) as response:
            response.raise_for_status()
            with temporary.open("wb") as out:
                for chunk in response.iter_bytes():
                    digest.update(chunk)
                    out.write(chunk)
        if sha256 and digest.hexdigest() != sha256:
            temporary.unlink()
            raise ValueError(f"checksum mismatch for {url}")
        temporary.replace(destination)

    def heartbeat(self, job_id: int, progress: str | None = None) -> None:
        response = self.http.post(f"/v1/jobs/{job_id}/heartbeat", json={"progress": progress} if progress else None)
        if response.status_code == 409:
            raise LeaseLost(job_id)
        response.raise_for_status()

    def result(self, job_id: int, outcome: dict) -> None:
        response = self.http.post(f"/v1/jobs/{job_id}/result", content=json.dumps(outcome),
                                  headers={"Content-Type": "application/json"})
        if response.status_code == 409:
            raise LeaseLost(job_id)
        response.raise_for_status()


class Cache:
    """Content-addressed download cache shared across jobs."""

    def __init__(self, root: Path, client: Client):
        self.root, self.client = root, client

    def get(self, kind: str, sha256: str | None, url: str) -> Path:
        if not sha256 or not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ValueError(f"missing or invalid {kind} checksum")
        path = self.root / kind / sha256
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            self.client.download(url, path, None if kind == "blobs" else sha256)
        return path


WRAPPER = ".aoc-prepare.sh"
WRAPPER_SCRIPT = """#!/bin/bash
# Added by the AoC runner. The build runs from a writable copy of the project inside the output
# directory, so `make` and friends build in place and `run` is a path inside the project.
# The harness supplies src/deps/out. Expose those paths in the build environment.
set -euo pipefail
shopt -s nullglob
src=$1 deps=$2 out=$3
tar -C "$src" --exclude=./{wrapper} -cf - . | tar -C "$out" --no-overwrite-dir --no-same-owner -xf -
debs=("$deps"/deb/*.deb)
if (( ${{#debs[@]}} )); then
    echo "aoc: installing ${{#debs[@]}} fetched package(s)"
    if ! DEBIAN_FRONTEND=noninteractive dpkg -i "${{debs[@]}}" > /tmp/aoc-dpkg.log 2>&1; then
        echo "aoc: package installation failed:"
        tail -n 40 /tmp/aoc-dpkg.log
        exit 1
    fi
    echo "aoc: packages installed"
fi
echo "aoc: building"
export SOURCE_DIR="$src" DEPS_DIR="$deps" OUTPUT_DIR="$out"
cd "$out"
touch /tmp/aoc-build-start
{build}
{finish}
"""

MISSING_RUN = """if [ ! -e "$out"/{target} ]; then
    echo "aoc: the build finished, but the run target '{shown}' does not exist."
    echo "aoc: files the build created or changed:"
    (cd "$out" && find . -newer /tmp/aoc-build-start -type f ! -path './.aoc-*' | sed 's|^\\./|  |' | head -n 20)
    echo "aoc: set run in submission.toml to one of these, or change the build to create '{shown}'."
    exit 1
fi
"""


def add_prepare_wrapper(project: Path, prepare: str, run: str = "run") -> tuple[str, tuple[str, list[str]]]:
    """Wrap the build (see WRAPPER_SCRIPT). Returns (prepare script, (run path, run args)) for bench."""
    launcher = commands.launcher_script(run)
    if launcher is not None:
        finish = (f'printf %s {shlex.quote(launcher)} > "$out/{commands.LAUNCHER}"\n'
                  f'chmod 755 "$out/{commands.LAUNCHER}"')
    else:
        # Folder uploads lose executable bits; make sure a directly run program is executable.
        path, _ = commands.direct_run(run)
        target = shlex.quote(path)
        finish = (MISSING_RUN.format(target=target, shown=path.replace("'", ""))
                  + f'if [ -f "$out"/{target} ]; then chmod a+rx "$out"/{target}; fi')
    (project / WRAPPER).write_text(WRAPPER_SCRIPT.format(
        wrapper=WRAPPER, build=commands.prepare_invocation(project, prepare), finish=finish))
    return WRAPPER, commands.run_target(run)


@functools.cache
def bench_help(bench: str) -> str:
    try:
        result = subprocess.run([*shlex.split(bench), "--help"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout


def bench_accepts(bench: str, flag: str) -> bool:
    return flag in bench_help(bench)


def bench_command(settings: RunnerSettings, job: dict, workdir: Path, project: Path,
                  cases: list[dict], fixtures: list[tuple[Path, Path]], manifest: Path | None) -> list[str]:
    command = [
        *shlex.split(settings.bench_command),
        "--work-dir", str(workdir / "bench"),
        "--project", str(project),
        "--prepare", job.get("prepare_override") or job["prepare"],
        "--run", (job.get("run_override") or (job["run"], []))[0],
    ]
    if bench_accepts(settings.bench_command, "--recipe"):
        recipe = workdir / "recipe.toml"
        chunks = []
        for case, (input_path, expected_path) in zip(cases, fixtures, strict=True):
            runs = case.get("runs", job["runs"]) + case.get("warmup", job["warmup"])
            chunks.append(f'[[case]]\ninput = {json.dumps(str(input_path.absolute()), ensure_ascii=False)}\n'
                          f'expected = {json.dumps(str(expected_path.absolute()), ensure_ascii=False)}\n'
                          f'[[case.batch]]\nruns = {runs}\n')
        recipe.write_text("\n".join(chunks))
        command += ["--recipe", str(recipe)]
    else:
        command += ["--runs", str(job["runs"]), "--warmup", str(job["warmup"])]
        for input_path, expected_path in fixtures:
            command += ["--input", str(input_path), "--expected", str(expected_path)]
    for argument in (job.get("run_override") or (job["run"], []))[1]:
        command += ["--run-arg", argument]
    if job.get("timeout"):
        command += ["--timeout", str(float(job["timeout"]))]
    if job.get("prepare_timeout") and bench_accepts(settings.bench_command, "--prepare-timeout"):
        command += ["--prepare-timeout", str(int(job["prepare_timeout"]))]
    if manifest is not None:
        command += ["--fetch", str(manifest)]
    if settings.bench_local:
        command.append("--local")
    return command


PROGRESS = "bench-progress: "


def run_bench(command: list[str], timeout: float, heartbeat, interval: float) -> tuple[int | None, str]:
    """Run bench, heartbeating while it works and reporting each bench-progress step as it happens.

    heartbeat(progress) is called with the latest step when it changes (at most every second), and
    with None otherwise. Returns (returncode or None on timeout, output without progress lines)."""
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
        deadline, next_beat = time.monotonic() + timeout, time.monotonic() + interval
        output = b""
        latest = {"step": None, "sent": None}

        def reader():
            nonlocal output
            case = None
            for line in iter(process.stdout.readline, b""):
                text = line.decode(errors="replace")
                if text.startswith(PROGRESS):
                    step = text[len(PROGRESS):].strip()
                    if step.startswith("case "):
                        case = step.removeprefix("case ")
                        latest["step"] = step
                    else:
                        latest["step"] = f"{step} · input {case}" if case else step
                    continue
                output = (output + line)[-LOG_LIMIT:]

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        try:
            while process.poll() is None:
                if time.monotonic() > deadline:
                    process.kill()
                    process.wait()
                    thread.join(5)
                    return None, output.decode(errors="replace")
                step = latest["step"]
                if step != latest["sent"] or time.monotonic() >= next_beat:
                    heartbeat(step if step != latest["sent"] else None)
                    latest["sent"] = step
                    next_beat = time.monotonic() + interval
                time.sleep(1)
        except BaseException:
            process.kill()
            raise
        thread.join(5)
        return process.returncode, output.decode(errors="replace")


def execute(settings: RunnerSettings, client: Client, job: dict) -> dict[int, dict]:
    """Build once per claim, then return an outcome for each leased input."""
    cache = Cache(settings.cache_dir, client)
    workdir = settings.work_dir / f"job-{job['job_id']}"
    cases = job.get("cases") or [job]
    job_ids = [case["job_id"] for case in cases]
    active = set(job_ids)

    def heartbeat(progress=None):
        for job_id in job_ids:
            if job_id not in active:
                continue
            try:
                client.heartbeat(job_id, progress)
            except LeaseLost:
                active.remove(job_id)
        if not active:
            raise LeaseLost(job["job_id"])

    shutil.rmtree(workdir, ignore_errors=True)
    workdir.mkdir(parents=True)
    try:
        heartbeat("downloading")
        blob = cache.get("blobs", job["tree_hash"], f"/v1/blobs/{job['tree_hash']}")
        project = workdir / "project"
        project.mkdir()
        with tarfile.open(blob, "r:gz") as archive:
            archive.extractall(project, filter="data")
        fixtures = []
        included = []
        for case in cases:
            job_id = case["job_id"]
            if job_id not in active:
                continue
            puzzle_input = case["input"]
            try:
                input_path = cache.get("inputs", puzzle_input["input_sha256"], f"/v1/inputs/{puzzle_input['id']}/input")
                expected_path = cache.get("inputs", puzzle_input["expected_sha256"],
                                          f"/v1/inputs/{puzzle_input['id']}/expected")
            except httpx.HTTPStatusError as error:
                if error.response.status_code not in (403, 404):
                    raise
                heartbeat()
                if job_id in active:
                    raise
                continue
            fixtures.append((input_path, expected_path))
            included.append(case)

        prepare_override, run_override = add_prepare_wrapper(project, job["prepare"], job["run"])
        job = {**job, "prepare_override": prepare_override, "run_override": run_override}
        manifest = None
        if job.get("manifest_toml"):
            manifest = workdir / "dependencies.toml"
            manifest.write_text(job["manifest_toml"])

        command = bench_command(settings, job, workdir, project, included, fixtures, manifest)
        log.info("job %s: %s", job["job_id"], shlex.join(command))
        interval = max(5.0, job.get("lease_seconds", 180) / 3)
        timeout = settings.job_timeout_seconds * len(fixtures)
        try:
            returncode, output = run_bench(command, timeout, heartbeat, interval)
        except OSError as error:
            failure = {"status": "harness_error", "error": f"could not start bench: {error}", "log": ""}
            return {case["job_id"]: failure for case in included}

        failure = missing_report(returncode, output, timeout)
        outcomes = {}
        for index, case in enumerate(included, 1):
            job_id = case["job_id"]
            if job_id not in active:
                continue
            directory = workdir / "bench"
            if len(included) > 1:
                directory = directory / "cases" / str(index)
            report_path = directory / "results" / "result.json"
            if report_path.is_file():
                try:
                    report = json.loads(report_path.read_text())
                    if not isinstance(report, dict):
                        raise ValueError("expected a JSON object")
                except (OSError, ValueError) as error:
                    outcomes[job_id] = {"status": "harness_error", "error": f"invalid case report: {error}", "log": output}
                else:
                    outcomes[job_id] = {"status": report.get("status", "harness_error"), "report": report, "log": output,
                                        "warmup": case.get("warmup", job["warmup"])}
            else:
                outcomes[job_id] = failure
        return outcomes
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def missing_report(returncode: int | None, output: str, timeout: float) -> dict:
    if returncode is None:
        return {"status": "harness_error", "log": output, "error": f"bench did not finish within {timeout} s"}
    failure = STAGE_FAILURE.findall(output)
    if failure:
        stage, message = failure[-1]
        return {"status": f"{stage}_failed", "failed_stage": stage, "error": message, "log": output}
    return {"status": "harness_error", "error": f"bench exited {returncode} without a report", "log": output}


def run_once(settings: RunnerSettings, client: Client, *, claim_wait: float = 0) -> dict | None:
    job = client.claim({"runner_version": VERSION, "bench_command": settings.bench_command,
                        "local": settings.bench_local,
                        "multi_input": bench_accepts(settings.bench_command, "repeat for multiple cases"),
                        "recipe": bench_accepts(settings.bench_command, "--recipe")}, wait=claim_wait)
    if job is None:
        return None
    try:
        outcomes = execute(settings, client, job)
    except LeaseLost:
        log.warning("job %s: lease lost, dropping it", job["job_id"])
        return {"job_id": job["job_id"], "status": "lease_lost"}
    except Exception as error:  # keep the daemon alive; report the failure
        log.exception("job %s crashed the runner", job["job_id"])
        failure = {"status": "harness_error", "error": f"runner error: {error}", "log": ""}
        outcomes = {case["job_id"]: failure for case in job.get("cases") or [job]}
    for job_id, outcome in outcomes.items():
        try:
            client.heartbeat(job_id, "uploading")
            client.result(job_id, outcome)
        except LeaseLost:
            log.warning("job %s: lease expired before the result was accepted", job_id)
            continue
        log.info("job %s finished: %s", job_id, outcome["status"])
    return {"job_id": job["job_id"], **outcomes.get(job["job_id"], {"status": "lease_lost"})}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="run at most one job, then exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = load_runner_settings()
    if not settings.token:
        parser.error("runner config needs a token")
    client = Client(settings)
    backoff = settings.poll_seconds
    while True:
        try:
            outcome = run_once(settings, client, claim_wait=0 if args.once else 25)
            backoff = settings.poll_seconds
        except httpx.HTTPError as error:
            # Tunnel down or cloud unreachable: retry with backoff, up to 5 minutes.
            log.warning("worker API unreachable: %s", error)
            outcome, backoff = None, min(backoff * 2, 300)
        if args.once:
            return
        if outcome is None:
            time.sleep(backoff)


if __name__ == "__main__":
    main()
