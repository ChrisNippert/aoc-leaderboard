"""Job queue: round-robin selection across users, leases and held-job promotion."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .models import Entry, Job, Submission, SubmissionActivity

MAX_ATTEMPTS = 3


def now() -> datetime:
    """Naive UTC, matching how SQLite stores datetimes."""
    return datetime.now(UTC).replace(tzinfo=None)


def pick_next(queued: list[tuple[int, int]], last_user: int | None) -> int | None:
    """Choose a job from (job_id, user_id) pairs in FIFO order.

    Takes the oldest job of the first user after `last_user` in user-id order,
    wrapping around. Pure, so it is easy to test.
    """
    oldest: dict[int, int] = {}
    for job_id, user_id in queued:
        oldest.setdefault(user_id, job_id)
    if not oldest:
        return None
    users = sorted(oldest)
    following = [u for u in users if last_user is None or u > last_user]
    return oldest[(following or users)[0]]


def last_claimed_user(session: Session) -> int | None:
    """The round-robin cursor: owner of the most recently claimed job. Stateless across restarts."""
    return session.scalar(
        select(Entry.user_id)
        .join(Submission, Submission.entry_id == Entry.id)
        .join(Job, Job.submission_id == Submission.id)
        .where(Job.claimed_at.is_not(None))
        .order_by(Job.claimed_at.desc(), Job.id.desc())
        .limit(1)
    )


def claim(session: Session, worker: str, lease_seconds: int, last_user: int | None = None) -> Job | None:
    """Atomically move the round-robin pick from queued to running under a lease."""
    if last_user is None:
        last_user = last_claimed_user(session)
    rows = session.execute(
        select(Job.id, Entry.user_id)
        .join(Submission, Job.submission_id == Submission.id)
        .join(Entry, Submission.entry_id == Entry.id)
        .where(Job.state == "queued")
        .order_by(Job.created_at, Job.id)
    ).all()
    job_id = pick_next([(row[0], row[1]) for row in rows], last_user)
    if job_id is None:
        return None
    current = now()
    claimed = session.execute(
        update(Job)
        .where(Job.id == job_id, Job.state == "queued")
        .values(state="running", worker=worker, claimed_at=current,
                lease_expires_at=current + timedelta(seconds=lease_seconds), attempts=Job.attempts + 1,
                progress="claimed", progress_at=current)
    ).rowcount
    job = session.get(Job, job_id) if claimed else None
    if job is not None:
        session.add(SubmissionActivity.for_submission(
            job.submission, "Benchmark started", worker, f"Job #{job.id} · {job.input.label}"))
    session.commit()
    return job


def extend_lease(session: Session, job_id: int, worker: str, lease_seconds: int,
                 progress: str | None = None) -> bool:
    values = {"lease_expires_at": now() + timedelta(seconds=lease_seconds)}
    if progress:
        values.update(progress=progress[:100], progress_at=now())
    extended = session.execute(
        update(Job)
        .where(Job.id == job_id, Job.state == "running", Job.worker == worker)
        .values(**values)
    ).rowcount
    session.commit()
    return bool(extended)


def expire_leases(session: Session) -> list[int]:
    """Requeue running jobs whose worker stopped heartbeating; give up after MAX_ATTEMPTS."""
    expired = session.scalars(
        select(Job).where(Job.state == "running", Job.lease_expires_at < now())
    ).all()
    for job in expired:
        worker = job.worker
        job.worker = job.lease_expires_at = job.progress = None
        job.state = "failed" if job.attempts >= MAX_ATTEMPTS else "queued"
        if job.state == "failed":
            job.finished_at = now()
            session.add(SubmissionActivity.for_submission(
                job.submission, "Benchmark failed", worker, f"Job #{job.id} · {job.input.label} · lease expired"))
    session.commit()
    return [job.id for job in expired]


def queue_jobs(session: Session, submission, inputs, kind: str, state: str = "held") -> list[Job]:
    """One job per input. Check-only inputs get kind "generality" whatever `kind` says."""
    jobs = [Job(submission=submission, input=puzzle_input, state=state,
                kind=kind if puzzle_input.timed else "generality") for puzzle_input in inputs]
    session.add_all(jobs)
    return jobs


def release_held(session: Session, max_queued_per_user: int) -> None:
    """Promote held jobs to queued while a user is under their cap."""
    held = session.execute(
        select(Job, Entry.user_id)
        .join(Submission, Job.submission_id == Submission.id)
        .join(Entry, Submission.entry_id == Entry.id)
        .where(Job.state.in_(("held", "queued")))
        .order_by(Job.created_at, Job.id)
    ).all()
    queued: dict[int, int] = {}
    for job, user_id in held:
        if job.state == "queued":
            queued[user_id] = queued.get(user_id, 0) + 1
    for job, user_id in held:
        if job.state == "held" and queued.get(user_id, 0) < max_queued_per_user:
            job.state = "queued"
            queued[user_id] = queued.get(user_id, 0) + 1
    session.commit()
