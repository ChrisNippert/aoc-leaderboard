from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from .. import boards
from ..config import Settings, load_settings
from ..db import init_db, make_engine
from ..models import Entry, Job, Puzzle, PuzzleInput, Submission, User
from ..scheduler import release_held
from ..storage import Storage
from ..upload import (Duplicate, Limits, UploadError, create_submission, new_workspace, same_tree_elsewhere,
                      unpack_archive, write_folder)
from .auth import current_user, get_session, require_admin

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


def fmt_ns(ns) -> str:
    if ns is None:
        return "–"
    for unit, size in (("s", 1e9), ("ms", 1e6), ("µs", 1e3)):
        if ns >= size:
            return f"{ns / size:.3f} {unit}"
    return f"{ns:.0f} ns"


templates.env.filters["ns"] = fmt_ns


def can_view_source(user: User, entry: Entry) -> bool:
    return user.is_admin or entry.user_id == user.id or entry.source_public


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    if settings.database_url.startswith("sqlite:///") and not settings.database_url.startswith("sqlite:///:"):
        Path(settings.database_url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
    app = FastAPI(title="AoC Leaderboard", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.storage = storage = Storage(settings.data_dir)
    app.state.sessionmaker = init_db(make_engine(settings.database_url))

    @app.middleware("http")
    async def same_origin_posts(request: Request, call_next):
        # Cookie auth lives in the proxy, so block cross-site form posts.
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin and urlsplit(origin).netloc != request.headers.get("host"):
                return PlainTextResponse("cross-origin request blocked", status_code=403)
        return await call_next(request)

    def render(request, name, user, **context):
        return templates.TemplateResponse(request, name, {"user": user, **context})

    def get_puzzle(session, day, part) -> Puzzle:
        puzzle = session.scalar(select(Puzzle).where(Puzzle.day == day, Puzzle.part == part))
        if puzzle is None:
            raise HTTPException(404, "no such puzzle")
        return puzzle

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/")
    def index(request: Request, user: User = Depends(current_user), session: Session = Depends(get_session)):
        puzzles = session.scalars(select(Puzzle).order_by(Puzzle.day, Puzzle.part)).all()
        leaders = {}
        for puzzle in puzzles:
            rows = boards.board(session, puzzle, settings.runs)
            leaders[puzzle.id] = rows[0][1] if rows else None
        return render(request, "index.html", user, puzzles=puzzles, leaders=leaders,
                      standings=boards.standings(session, settings.runs))

    @app.get("/puzzles/{day}/{part}")
    def puzzle_board(request: Request, day: int, part: int, view: str = "pb",
                     user: User = Depends(current_user), session: Session = Depends(get_session)):
        puzzle = get_puzzle(session, day, part)
        view = "entries" if view == "entries" else "pb"
        return render(request, "puzzle.html", user, puzzle=puzzle, view=view,
                      rows=boards.board(session, puzzle, settings.runs, view))

    @app.get("/submit")
    def submit_form(request: Request, day: int | None = None, part: int | None = None, entry: str = "",
                    user: User = Depends(current_user), session: Session = Depends(get_session)):
        puzzles = session.scalars(select(Puzzle).order_by(Puzzle.day, Puzzle.part)).all()
        return render(request, "submit.html", user, puzzles=puzzles, day=day, part=part, entry=entry, error=None)

    @app.post("/submit")
    async def submit(request: Request, user: User = Depends(current_user), session: Session = Depends(get_session)):
        length = int(request.headers.get("content-length") or 0)
        if length > settings.max_upload_mib << 20:
            raise HTTPException(413, f"upload larger than {settings.max_upload_mib} MiB")
        form = await request.form(max_files=settings.max_files + 1, max_fields=50)
        puzzles = session.scalars(select(Puzzle).order_by(Puzzle.day, Puzzle.part)).all()
        try:
            day, part = (int(x) for x in str(form.get("puzzle", "")).split("-"))
        except ValueError:
            day = part = None
        entry_name = str(form.get("entry", "")).strip().lower()
        archive = form.get("archive")
        folder = [f for f in form.getlist("folder") if isinstance(f, UploadFile) and f.filename]
        limits = Limits.from_settings(settings)

        def fail(message, status=400):
            return templates.TemplateResponse(request, "submit.html", {
                "user": user, "puzzles": puzzles, "day": day, "part": part, "entry": entry_name,
                "error": message}, status_code=status)

        try:
            if day is None:
                raise UploadError("choose a puzzle")
            puzzle = get_puzzle(session, day, part)
            with new_workspace() as temporary:
                root = Path(temporary) / "project"
                root.mkdir()
                if isinstance(archive, UploadFile) and archive.filename:
                    upload = Path(temporary) / "upload"
                    with upload.open("wb") as out:
                        while chunk := await archive.read(1 << 20):
                            out.write(chunk)
                    unpack_archive(upload, archive.filename, root, limits)
                elif folder:
                    write_folder([(f.filename, await f.read()) for f in folder], root, limits)
                else:
                    raise UploadError("attach an archive or choose a folder")
                submission = create_submission(session, storage, settings, user=user, puzzle=puzzle,
                                               entry_name=entry_name, project_root=root)
        except Duplicate as duplicate:
            return fail(f"Duplicate: this project is identical to "
                        f"v{duplicate.submission.version} of {entry_name} (submission #{duplicate.submission.id}).",
                        409)
        except UploadError as error:
            return fail(str(error))
        release_held(session, settings.max_queued_per_user)
        others = same_tree_elsewhere(session, user, puzzle, submission.tree_hash, entry_name)
        note = "&same=" + ",".join(e.name for e in others) if others else ""
        return RedirectResponse(f"/submissions/{submission.id}?new=1{note}", status_code=303)

    @app.get("/submissions/{submission_id}")
    def submission_detail(request: Request, submission_id: int, new: int = 0, same: str = "",
                          user: User = Depends(current_user), session: Session = Depends(get_session)):
        submission = session.get(Submission, submission_id)
        if submission is None:
            raise HTTPException(404)
        entry = submission.entry
        result = boards.official_result(submission)
        visible = can_view_source(user, entry)
        files = storage.list_files(submission.tree_hash) if visible else []
        return render(request, "submission.html", user, submission=submission, entry=entry, result=result,
                      score=boards.submission_score(submission, settings.runs), visible=visible, files=files,
                      owner=entry.user_id == user.id, new=new, same=[s for s in same.split(",") if s],
                      job=max(submission.jobs, key=lambda j: j.id) if submission.jobs else None)

    @app.get("/submissions/{submission_id}/source/{path:path}")
    def submission_source(submission_id: int, path: str, user: User = Depends(current_user),
                          session: Session = Depends(get_session)):
        submission = session.get(Submission, submission_id)
        if submission is None or not can_view_source(user, submission.entry):
            raise HTTPException(404)
        data = storage.read_file(submission.tree_hash, path)
        if data is None:
            raise HTTPException(404)
        return PlainTextResponse(data.decode(errors="replace"),
                                 headers={"Content-Security-Policy": "default-src 'none'"})

    @app.get("/entries/{entry_id}")
    def entry_detail(request: Request, entry_id: int, user: User = Depends(current_user),
                     session: Session = Depends(get_session)):
        entry = session.get(Entry, entry_id)
        if entry is None:
            raise HTTPException(404)
        return render(request, "entry.html", user, entry=entry, owner=entry.user_id == user.id,
                      history=boards.pb_history(entry, settings.runs))

    @app.post("/entries/{entry_id}/visibility")
    async def entry_visibility(request: Request, entry_id: int, user: User = Depends(current_user),
                               session: Session = Depends(get_session)):
        entry = session.get(Entry, entry_id)
        if entry is None or entry.user_id != user.id:
            raise HTTPException(404)
        form = await request.form()
        entry.source_public = form.get("public") == "1"
        session.commit()
        return RedirectResponse(f"/entries/{entry.id}", status_code=303)

    @app.get("/me")
    def my_entries(request: Request, user: User = Depends(current_user), session: Session = Depends(get_session)):
        entries = session.scalars(select(Entry).where(Entry.user_id == user.id)
                                  .join(Puzzle).order_by(Puzzle.day, Puzzle.part, Entry.name)).all()
        return render(request, "me.html", user, entries=entries,
                      best={e.id: min((s for _, s, _ in boards.pb_history(e, settings.runs) if s),
                                      key=lambda s: s.mean_ns, default=None) for e in entries})

    # --- admin ---

    @app.get("/admin")
    def admin(request: Request, user: User = Depends(require_admin), session: Session = Depends(get_session)):
        puzzles = session.scalars(select(Puzzle).order_by(Puzzle.day, Puzzle.part)).all()
        jobs = session.scalars(select(Job).where(Job.state.in_(("held", "queued", "running")))
                               .order_by(Job.created_at)).all()
        recent = session.scalars(select(Job).where(Job.state.in_(("done", "failed")))
                                 .order_by(Job.finished_at.desc()).limit(20)).all()
        return render(request, "admin.html", user, puzzles=puzzles, jobs=jobs, recent=recent, error=None)

    @app.post("/admin/puzzles")
    async def admin_puzzle(request: Request, user: User = Depends(require_admin),
                           session: Session = Depends(get_session)):
        form = await request.form()
        try:
            day, part = int(form["day"]), int(form["part"])
            if not (1 <= day <= 25 and part in (1, 2)):
                raise ValueError
        except (KeyError, ValueError):
            raise HTTPException(400, "day must be 1-25 and part 1 or 2")
        kind = "generality" if form.get("kind") == "generality" else "official"
        puzzle = session.scalar(select(Puzzle).where(Puzzle.day == day, Puzzle.part == part))
        if puzzle is None:
            puzzle = Puzzle(day=day, part=part)
            session.add(puzzle)
        puzzle.title = str(form.get("title") or "").strip() or puzzle.title
        input_file, expected_file = form.get("input"), form.get("expected")
        if isinstance(input_file, UploadFile) and input_file.filename:
            data = await input_file.read()
            if isinstance(expected_file, UploadFile) and expected_file.filename:
                expected = await expected_file.read()
            else:
                expected = str(form.get("expected_text") or "").encode()
            if not data or not expected.strip():
                raise HTTPException(400, "input and expected answer are both required")
            if not expected.endswith(b"\n"):
                expected += b"\n"
            row = None
            if kind == "official":
                row = session.scalar(select(PuzzleInput).where(PuzzleInput.puzzle == puzzle,
                                                               PuzzleInput.kind == "official"))
            if row is None:
                row = PuzzleInput(puzzle=puzzle, kind=kind, input_path="", expected_path="")
                session.add(row)
            session.flush()
            input_path, expected_path = storage.save_input(row.id, data, expected)
            row.input_path, row.expected_path = str(input_path.resolve()), str(expected_path.resolve())
        session.commit()
        return RedirectResponse("/admin", status_code=303)

    @app.post("/admin/submissions/{submission_id}/rerun")
    def admin_rerun(submission_id: int, user: User = Depends(require_admin),
                    session: Session = Depends(get_session)):
        submission = session.get(Submission, submission_id)
        if submission is None:
            raise HTTPException(404)
        official = session.scalar(select(PuzzleInput).where(PuzzleInput.puzzle_id == submission.entry.puzzle_id,
                                                            PuzzleInput.kind == "official"))
        session.add(Job(submission=submission, input=official, kind="rerun", state="queued"))
        session.commit()
        return RedirectResponse(f"/submissions/{submission_id}", status_code=303)

    return app
