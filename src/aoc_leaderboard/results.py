"""Store a worker's outcome for a job: the raw report plus denormalized samples."""

from sqlalchemy.orm import Session

from .models import Job, Result, Sample, SubmissionActivity
from .scheduler import now

LOG_LIMIT = 256 * 1024


def _int(value):
    return value if type(value) is int else None


def samples_from_report(report: dict | None, warmup: int = 0) -> list[Sample]:
    if not report:
        return []
    verification = report.get("verification")
    groups = [("verification", [verification] if isinstance(verification, dict) else [])]
    if report.get("timing") == "recipe":
        warmups, measured = [], []
        # Each guest starts cold. Its first executions are warm-ups for that guest.
        for batch in report.get("batches") or []:
            runs = batch.get("runs") or []
            warmups.extend(runs[:warmup])
            measured.extend(runs[warmup:])
        groups.extend((("warmup", warmups), ("measured", measured)))
    else:
        groups.extend((("warmup", report.get("warmup_runs") or []),
                       ("measured", report.get("measured_runs") or report.get("runs") or [])))
    groups.append(("baseline", report.get("baseline_runs") or []))
    samples = []
    for phase, runs in groups:
        for idx, run in enumerate(runs):
            if not isinstance(run, dict):
                continue
            usage = run.get("rusage") if isinstance(run.get("rusage"), dict) else {}
            host = run.get("host") if isinstance(run.get("host"), dict) else {}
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
    """outcome: status, failed_stage, error, log, report (result.json or None)."""
    report = outcome.get("report")
    if report is not None and not isinstance(report, dict):
        raise ValueError("report must be an object")
    image = (report or {}).get("runner_image_id")
    image = image.removeprefix("sha256:") if isinstance(image, str) else None
    result = Result(
        job=job, status=str(outcome.get("status") or "harness_error")[:40],
        failed_stage=(str(outcome["failed_stage"])[:20] if outcome.get("failed_stage") else None),
        error=(str(outcome["error"])[:8192] if outcome.get("error") else None),
        log=str(outcome.get("log") or "")[-LOG_LIMIT:],
        report=report, rootfs_sha256=image[:64] if image else None,
        samples=samples_from_report(report, outcome.get("warmup", 0)),
    )
    session.add(result)
    job.state = "done" if report is not None else "failed"
    job.finished_at = now()
    job.lease_expires_at = None
    job.progress = None
    session.add(SubmissionActivity.for_submission(
        job.submission, "Benchmark finished", job.worker, f"Job #{job.id} · {job.input.label} · {result.status}"))
    session.commit()
    return result
