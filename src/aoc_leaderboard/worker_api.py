"""Pull-only API for benchmark workers. Bind it to localhost on the cloud host; workers reach it
through an SSH tunnel they open themselves. It is a separate ASGI app so the public proxy never
routes to it.

Run with: AOC_LB_CONFIG=config.toml uv run uvicorn --factory aoc_leaderboard.worker_api:create_app \
          --host 127.0.0.1 --port 9001
"""

import asyncio
import hmac
import re
from time import monotonic

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from .config import Settings, load_settings
from .db import init_db, make_engine
from .models import Job, PuzzleInput, Worker
from .results import record
from .scheduler import claim, claim_batch, expire_leases, extend_lease, now, release_held
from .storage import Storage
from .vendor import fetch_manifest

HASH = re.compile(r"^[0-9a-f]{64}$")
MAX_RESULT_BYTES = 8 << 20


class Outcome(BaseModel):
    status: str
    failed_stage: str | None = None
    error: str | None = None
    log: str = ""
    report: dict | None = None
    warmup: int = Field(0, ge=0, le=100)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    app = FastAPI(title="AoC worker API", docs_url=None, redoc_url=None, openapi_url=None)
    storage = Storage(settings.data_dir)
    maker = init_db(make_engine(settings.database_url))
    app.state.sessionmaker = maker

    def session_dep():
        with maker() as session:
            yield session

    def worker_dep(request: Request, session: Session = Depends(session_dep)) -> str:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        name = request.headers.get("x-worker", "")
        expected = settings.worker_tokens.get(name)
        if scheme.lower() != "bearer" or not expected or not hmac.compare_digest(token.encode(), str(expected).encode()):
            raise HTTPException(401, "invalid worker credentials")
        worker = session.scalar(select(Worker).where(Worker.name == name))
        if worker is None:
            worker = Worker(name=name)
            session.add(worker)
        worker.last_seen_at = now()
        session.commit()
        return name

    def owned_job(session: Session, job_id: int, worker: str) -> Job:
        job = session.get(Job, job_id)
        if job is None or job.state != "running" or job.worker != worker:
            raise HTTPException(409, "job is not leased to this worker")
        return job

    def try_claim(worker: str, info: dict | None, session: Session, multi_input: bool, recipe: bool):
        if info:
            row = session.scalar(select(Worker).where(Worker.name == worker))
            row.info = {str(k)[:50]: str(v)[:500] for k, v in list(info.items())[:20]}
            session.commit()
        expire_leases(session)
        release_held(session, settings.max_queued_per_user)
        if multi_input or recipe:
            jobs = claim_batch(session, worker, settings.lease_seconds, recipe=recipe)
            job = jobs[0] if jobs else None
        else:
            job = claim(session, worker, settings.lease_seconds)
            jobs = [job] if job is not None else []
        if job is None:
            return None
        submission, puzzle_input = job.submission, job.input
        puzzle = submission.entry.puzzle
        manifest = fetch_manifest.render_manifest(submission.manifest) if submission.manifest else None
        # A check-only input needs one correct run, not timings.
        def run_settings(row):
            if not row.timed:
                return {"runs": 1, "warmup": 0}
            return {"runs": puzzle.runs or settings.runs,
                    "warmup": puzzle.warmup if puzzle.warmup is not None else settings.warmup}

        def input_data(puzzle_input):
            return {"id": puzzle_input.id, "name": puzzle_input.label, "input_sha256": puzzle_input.input_sha256,
                    "expected_sha256": puzzle_input.expected_sha256}

        payload = {
            "job_id": job.id,
            "lease_seconds": settings.lease_seconds,
            **run_settings(puzzle_input),
            "timeout": puzzle.timeout_seconds,  # None: the worker's default
            "prepare_timeout": puzzle.build_timeout_seconds,
            "tree_hash": submission.tree_hash,
            "prepare": submission.prepare_script,
            "run": submission.run_path,
            "manifest_toml": manifest,
            "input": input_data(puzzle_input),
        }
        if len(jobs) > 1:
            payload["cases"] = [{"job_id": member.id, "input": input_data(member.input), **run_settings(member.input)}
                                for member in jobs]
        return payload

    @app.post("/v1/claim")
    async def claim_job(request: Request, info: dict | None = None, wait: float = Query(0, ge=0, le=30),
                        worker: str = Depends(worker_dep)):
        multi_input = (info or {}).get("multi_input") is True
        recipe = (info or {}).get("recipe") is True

        def attempt(info):
            with maker() as session:
                return try_claim(worker, info, session, multi_input, recipe)

        deadline = monotonic() + wait
        job = await run_in_threadpool(attempt, info)
        while job is None and (remaining := deadline - monotonic()) > 0:
            # The web app writes to the shared database in a separate process.
            await asyncio.sleep(min(1, remaining))
            if await request.is_disconnected():
                break
            job = await run_in_threadpool(attempt, None)
        return job if job is not None else Response(status_code=204)

    @app.get("/v1/blobs/{tree_hash}")
    def blob(tree_hash: str, worker: str = Depends(worker_dep)):
        path = storage.blob_path(tree_hash) if HASH.match(tree_hash) else None
        if path is None or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, media_type="application/gzip")

    @app.get("/v1/inputs/{input_id}/{which}")
    def puzzle_input(input_id: int, which: str, worker: str = Depends(worker_dep),
                     session: Session = Depends(session_dep)):
        row = session.get(PuzzleInput, input_id)
        if row is None or which not in ("input", "expected"):
            raise HTTPException(404)
        # Only hand inputs to a worker that holds a lease on a job using them.
        leased = session.scalar(select(Job.id).where(Job.input_id == input_id, Job.state == "running",
                                                     Job.worker == worker).limit(1))
        if leased is None:
            raise HTTPException(403, "no leased job uses this input")
        input_file, expected_file = storage.input_files(row.id)
        path = input_file if which == "input" else expected_file
        if not path.is_file():
            raise HTTPException(404, "input file missing on the server")
        return FileResponse(path, media_type="application/octet-stream")

    @app.post("/v1/jobs/{job_id}/heartbeat")
    def heartbeat(job_id: int, body: dict | None = None, worker: str = Depends(worker_dep),
                  session: Session = Depends(session_dep)):
        progress = (body or {}).get("progress")
        progress = str(progress) if progress is not None else None
        if not extend_lease(session, job_id, worker, settings.lease_seconds, progress):
            raise HTTPException(409, "job is not leased to this worker")
        return {"lease_seconds": settings.lease_seconds}

    @app.post("/v1/jobs/{job_id}/result")
    async def result(job_id: int, request: Request, worker: str = Depends(worker_dep),
                     session: Session = Depends(session_dep)):
        body = await request.body()
        if len(body) > MAX_RESULT_BYTES:
            raise HTTPException(413, "result too large")
        outcome = Outcome.model_validate_json(body)
        job = owned_job(session, job_id, worker)
        record(session, job, outcome.model_dump())
        return {"ok": True}

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    return app
