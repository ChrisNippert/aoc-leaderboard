"""Round-robin job selection across users, so one heavy submitter can't starve others."""

from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .models import Entry, Job, Submission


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


def claim(session: Session, worker: str, last_user: int | None) -> Job | None:
    """Atomically move the round-robin pick from queued to running."""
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
    claimed = session.execute(
        update(Job)
        .where(Job.id == job_id, Job.state == "queued")
        .values(state="running", worker=worker, claimed_at=datetime.now(UTC))
    ).rowcount
    session.commit()
    return session.get(Job, job_id) if claimed else None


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
