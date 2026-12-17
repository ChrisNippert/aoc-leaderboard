"""Worker daemon: claim jobs round robin, run prog-bench, store the raw report.

Run with: AOC_LB_CONFIG=config.toml uv run python -m aoc_leaderboard.runner
"""

import argparse
import json
import logging
import re
import shlex
import socket
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import update
from sqlalchemy.orm import Session

from .config import Settings, load_settings
from .db import init_db, make_engine
from .models import Job, Result, Sample
from .scheduler import claim, release_held
from .storage import Storage

log = logging.getLogger("aoc_leaderboard.runner")
STAGE_FAILURE = re.compile(r"^(setup|fetch|prepare|benchmark) failed: (.*)$", re.MULTILINE)
LOG_LIMIT = 256 * 1024


def bench_command(settings: Settings, job: Job, workdir: Path, project: Path, manifest: Path | None) -> list[str]:
    submission = job.submission
    command = [
        *shlex.split(settings.bench_command),
        "--work-dir", str(workdir / "bench"),
        "--project", str(project),
        "--prepare", submission.prepare_script,
        "--run", submission.run_path,
        "--input", job.input.input_path,
        "--expected", job.input.expected_path,
        "--runs", str(settings.runs),
        "--warmup", str(settings.warmup),
    ]
    if manifest is not None:
        command += ["--fetch", str(manifest)]
    if settings.bench_local:
        command.append("--local")
    return command


def render_manifest(settings: Settings, manifest: dict) -> str:
    from .upload import load_fetch_manifest

    return load_fetch_manifest(settings.prog_bench_dir).render_manifest(manifest)


def execute(settings: Settings, storage: Storage, job: Job) -> dict:
    """Run bench for a job. Returns fields for a Result row (plus 'samples')."""
    workdir = storage.job_dir(job.id)
    storage.clean_job(job.id)
    workdir.mkdir(parents=True)
    project = workdir / "project"
    storage.extract_tree(job.submission.tree_hash, project)
    manifest = None
    if job.submission.manifest:
        manifest = workdir / "dependencies.toml"
        manifest.write_text(render_manifest(settings, job.submission.manifest))

    command = bench_command(settings, job, workdir, project, manifest)
    log.info("job %s: %s", job.id, shlex.join(command))
    try:
        completed = subprocess.run(command, capture_output=True, text=True, errors="replace",
                                   timeout=settings.job_timeout_seconds)
        output, returncode = completed.stdout + completed.stderr, completed.returncode
    except subprocess.TimeoutExpired as error:
        output = ((error.stdout or b"").decode(errors="replace") if isinstance(error.stdout, bytes) else error.stdout or "")
        return {"status": "harness_error", "failed_stage": None, "log": output[-LOG_LIMIT:],
                "error": f"bench did not finish within {settings.job_timeout_seconds} s", "report": None}
    except OSError as error:
        return {"status": "harness_error", "failed_stage": None, "log": "",
                "error": f"could not start bench: {error}", "report": None}

    report_path = workdir / "bench" / "results" / "result.json"
    if report_path.is_file():
        report = json.loads(report_path.read_text())
        return {"status": report.get("status", "harness_error"), "failed_stage": None, "error": None,
                "report": report, "log": output[-LOG_LIMIT:]}
    failure = STAGE_FAILURE.findall(output)
    stage, message = failure[-1] if failure else (None, f"bench exited {returncode} without a report")
    return {"status": f"{stage}_failed" if stage else "harness_error", "failed_stage": stage,
            "error": message, "report": None, "log": output[-LOG_LIMIT:]}


def _int(value):
    return value if type(value) is int else None


def samples_from_report(report: dict | None) -> list[Sample]:
    if not report:
        return []
    groups = [("verification", [report["verification"]] if report.get("verification") else [])]
    groups += [(phase, report.get(f"{phase}_runs") or []) for phase in ("warmup", "measured", "baseline")]
    samples = []
    for phase, runs in groups:
        for idx, run in enumerate(runs):
            usage, host = run.get("rusage") or {}, run.get("host") or {}
            samples.append(Sample(
                phase=phase, idx=idx, status=str(run.get("status", "unknown"))[:40],
                wall_time_ns=_int(run.get("wall_time_ns")),
                user_time_ns=_int(usage.get("user_time_ns")),
                system_time_ns=_int(usage.get("system_time_ns")),
                max_rss_kib=_int(usage.get("max_rss_kib")),
                host_wall_time_ns=_int(host.get("wall_time_ns")),
            ))
    return samples


def record(session: Session, job: Job, outcome: dict) -> Result:
    report = outcome["report"]
    image = (report or {}).get("runner_image_id") or ""
    result = Result(
        job=job, status=outcome["status"][:40], failed_stage=outcome["failed_stage"], error=outcome["error"],
        log=outcome["log"], report=report,
        rootfs_sha256=image.removeprefix("sha256:") or None,
        samples=samples_from_report(report),
    )
    session.add(result)
    job.state = "done" if report is not None else "failed"
    job.finished_at = datetime.now(UTC)
    session.commit()
    return result


def recover(session: Session, worker: str) -> None:
    """Requeue jobs this worker was running when it stopped."""
    session.execute(update(Job).where(Job.state == "running", Job.worker == worker)
                    .values(state="queued", worker=None, claimed_at=None))
    session.commit()


def run_once(session: Session, settings: Settings, storage: Storage, worker: str, last_user: int | None):
    release_held(session, settings.max_queued_per_user)
    job = claim(session, worker, last_user)
    if job is None:
        return None, last_user
    user_id = job.submission.entry.user_id
    try:
        outcome = execute(settings, storage, job)
    except Exception as error:  # keep the daemon alive; the job is marked failed
        log.exception("job %s crashed the runner", job.id)
        outcome = {"status": "harness_error", "failed_stage": None, "error": f"runner error: {error}",
                   "report": None, "log": ""}
    result = record(session, job, outcome)
    storage.clean_job(job.id)
    log.info("job %s finished: %s", job.id, result.status)
    return result, user_id


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="run at most one job, then exit")
    parser.add_argument("--worker", default=socket.gethostname())
    parser.add_argument("--poll", type=float, default=5.0)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = load_settings()
    storage = Storage(settings.data_dir)
    maker = init_db(make_engine(settings.database_url))
    last_user = None
    with maker() as session:
        recover(session, args.worker)
    while True:
        with maker() as session:
            result, last_user = run_once(session, settings, storage, args.worker, last_user)
        if args.once:
            return
        if result is None:
            time.sleep(args.poll)


if __name__ == "__main__":
    main()
