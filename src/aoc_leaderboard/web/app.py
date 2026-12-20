import asyncio
import hashlib
import shutil
import re
from time import monotonic
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from sqlalchemy import case, delete, func, select, update
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from .. import boards, profiles
from ..config import Settings, load_settings
from ..db import init_db, make_engine
from ..models import CATEGORIES, Entry, Job, LoginSession, Puzzle, PuzzleInput, Submission, SubmissionActivity, User, Worker
from ..names import Namer
from ..scheduler import now, queue_jobs, release_held
from ..storage import Storage
from ..treehash import IGNORED_DIRS
from ..upload import (ARCHIVE_SUFFIXES, Duplicate, Limits, UploadError, create_submission, new_workspace,
                      same_tree_elsewhere, unpack_archive, write_folder)
from .auth import (COOKIE, LOGIN, LoginRequired, current_user, end_session, get_session, issue_key, require_admin,
                   start_session, user_for_key)

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


def fmt_ns(ns) -> str:
    if ns is None:
        return "–"
    for unit, size in (("s", 1e9), ("ms", 1e6), ("µs", 1e3)):
        if ns >= size:
            return f"{ns / size:.3f} {unit}"
    return f"{ns:.0f} ns"


templates.env.filters["ns"] = fmt_ns

STEPS = [("claimed", "Picked up"), ("downloading", "Downloading"), ("fetch", "Fetching dependencies"),
         ("prepare", "Building"), ("verification", "Checking output"),
         ("measured", "Warm-up and timed runs"), ("baseline", "Baseline"), ("uploading", "Uploading results")]
STEP_NAMES = {**dict(STEPS), "case": "Input"}
BUSY_STATES = {"held", "queued", "running"}


def progress_label(progress: str | None) -> str:
    """'measured 3/10' -> 'Timed runs 3 of 10'."""
    if not progress:
        return ""
    step, _, count = progress.partition(" ")
    label = STEP_NAMES.get(step, step)
    return f"{label} {count.replace('/', ' of ')}" if count else label


def progress_steps(progress: str | None) -> list[tuple[str, str]]:
    """Each step with its state ('done', 'current', 'todo') for the progress indicator."""
    current = (progress or "").partition(" ")[0]
    keys = [key for key, _ in STEPS]
    position = keys.index(current) if current in keys else -1
    return [(label, "done" if i < position else "current" if i == position else "todo")
            for i, (_, label) in enumerate(STEPS)]


templates.env.filters["progress"] = progress_label
templates.env.globals["progress_steps"] = progress_steps
# The submit page skips these in folder uploads before sending, as the server would.
templates.env.globals["ignored_dirs"] = sorted(IGNORED_DIRS)
templates.env.globals["categories"] = CATEGORIES
templates.env.globals["default_category"] = "human"
templates.env.globals["metrics"] = boards.METRICS


def fmt_kib(value) -> str:
    """Peak memory in KiB as a short human string."""
    if value is None:
        return "–"
    return f"{value / 1024:.2f} MiB" if value >= 1024 else f"{value:.0f} KiB"


templates.env.filters["kib"] = fmt_kib


def fmt_score(value, metric: str = "time", multi: bool = False) -> str:
    """A board value: time or memory, a ratio to the best when several inputs are combined, or tokens."""
    if value is None:
        return "–"
    if metric == "size":
        return f"{int(value.mean_ns)} tok"
    if multi:
        return f"×{value.mean_ns:.3f}"
    return fmt_kib(value.mean_ns) if metric == "memory" else fmt_ns(value.mean_ns)


templates.env.globals["fmt_score"] = fmt_score

DESCRIPTION_LINK = re.compile(r"\[([^\]\r\n]+)\]\((https?://[^\s()]+)\)", re.IGNORECASE)


def puzzle_description(text: str) -> Markup:
    parts = []
    end = 0
    for link in DESCRIPTION_LINK.finditer(text):
        label, url = link.groups()
        parts.extend((escape(text[end:link.start()]), Markup('<a href="{}">{}</a>').format(url, label)))
        end = link.end()
    parts.append(escape(text[end:]))
    return Markup("").join(parts)


templates.env.filters["puzzle_description"] = puzzle_description


# Boards show human-written entries unless the viewer picks another category or "all".
DEFAULT_CATEGORY = "human"


def board_filter(language: str, category: str) -> boards.Filter:
    """Filter from query parameters, ignoring values that can't match anything ("all" matches all)."""
    return boards.Filter(language=language.strip()[:50], category=category if category in CATEGORIES else "")


def can_view_source(user: User, entry: Entry) -> bool:
    return user.is_admin or entry.user_id == user.id or entry.source_public


async def stream_events(snapshot, interval):
    initial = await run_in_threadpool(snapshot)

    async def events():
        state, html, busy = initial
        last_sent = monotonic()
        while True:
            if html is not None:
                # Each line of an SSE payload needs its own data field.
                yield "".join(f"data: {line}\n" for line in html.splitlines()) + "\n"
                last_sent = monotonic()
            if not busy:
                yield "event: done\ndata: complete\n\n"
                return
            if monotonic() - last_sent >= 15:
                yield ": keep-alive\n\n"
                last_sent = monotonic()
            await asyncio.sleep(interval)
            state, html, busy = await run_in_threadpool(snapshot, state)

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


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

    @app.exception_handler(LoginRequired)
    async def login_required(request: Request, _error):
        if request.method == "GET":
            target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            return RedirectResponse(f"/login?next={quote(target)}", status_code=303)
        return PlainTextResponse("not signed in", status_code=401)

    def render(request, template, user, status_code=200, standings_anonymous=False, **context):
        namer = Namer(user, settings.secret_key, standings_anonymous)
        return templates.TemplateResponse(request, template, {
            "user": user, "name": namer, "auth_mode": settings.auth_mode,
            "max_upload_mib": settings.max_upload_mib, "max_files": settings.max_files, **context},
            status_code=status_code)

    def safe_next(value: str) -> str:
        return value if value.startswith("/") and not value.startswith("//") else "/"

    @app.get("/login")
    def login_form(request: Request, next: str = "/"):
        return templates.TemplateResponse(request, "login.html", {"user": None, "next": safe_next(next), "error": None})

    @app.post("/login")
    async def login(request: Request, session: Session = Depends(get_session)):
        if settings.auth_mode != "keys":
            raise HTTPException(404)
        form = await request.form()
        target = safe_next(str(form.get("next") or "/"))
        user = user_for_key(session, str(form.get("key") or ""))
        if user is None:
            return templates.TemplateResponse(request, "login.html", {
                "user": None, "next": target, "error": "That key isn't valid."}, status_code=401)
        token = start_session(session, user, settings.session_days)
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(COOKIE, token, max_age=settings.session_days * 86400, httponly=True,
                            secure=settings.cookie_secure, samesite="lax")
        return response

    @app.post("/logout")
    def logout(request: Request, session: Session = Depends(get_session)):
        end_session(session, request.cookies.get(COOKIE))
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(COOKIE)
        return response

    def get_puzzle(session, puzzle_id) -> Puzzle:
        puzzle = session.get(Puzzle, puzzle_id) if puzzle_id is not None else None
        if puzzle is None:
            raise HTTPException(404, "no such puzzle")
        return puzzle

    def puzzle_list(session) -> list[Puzzle]:
        return sorted(session.scalars(select(Puzzle)).all(), key=lambda p: p.sort_key)

    @app.get("/rules")
    def rules(request: Request, session: Session = Depends(get_session)):
        # Public, so invitees can read the rules before signing in.
        try:
            user = current_user(request, session)
        except (LoginRequired, HTTPException):
            user = None
        return render(request, "rules.html", user, runs=settings.runs, warmup=settings.warmup)

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    def board_response(request, page, fragment, user, only, by, submissions, build, **context):
        """Send each reachable filter view once so the browser can switch without fetching."""
        languages = context["languages"]
        labels = {language.casefold(): language for language in languages}
        if only.language:
            selected = labels.get(only.language.casefold())
            if selected is None:
                languages = sorted([*languages, only.language], key=str.casefold)
            else:
                only = boards.Filter(selected, only.category)

        choices = {only}
        for submission in submissions:
            language = labels.get((submission.language or "").casefold(), "")
            for lang in ("", language):
                for category in ("", submission.category):
                    choices.add(boards.Filter(lang, category))

        states, fragments, fragment_ids = [], [], {}
        initial = ""
        for choice in [*sorted(choices, key=lambda f: (f.language, f.category)), None]:
            # Combinations without eligible submissions share one empty view per metric.
            keys = (choice.language, choice.category or "all") if choice is not None else (None, None)
            for metric, values in build(choice).items():
                html = render(request, fragment, user, **context, only=choice or boards.Filter(" "),
                              by=metric, **values).body.decode()
                if choice == only and metric == by:
                    initial = html
                index = fragment_ids.setdefault(html, len(fragments))
                if index == len(fragments):
                    fragments.append(html)
                states.append([*keys, metric, index])

        context["languages"] = languages
        return render(request, page, user, **context, only=only, by=by, board_html=Markup(initial),
                      board_views={"states": states, "fragments": fragments})

    @app.get("/")
    def index(request: Request, language: str = "", category: str = DEFAULT_CATEGORY, by: str = "time",
              user: User = Depends(current_user), session: Session = Depends(get_session)):
        only = board_filter(language, category)
        by = by if by in boards.METRICS else "time"
        puzzles = puzzle_list(session)
        passing = {puzzle.id: boards.passing_submissions(session, puzzle, settings.runs) for puzzle in puzzles}

        def build(choice):
            scores = {puzzle_id: boards.score_passing([row for row in rows if choice is not None and choice.matches(row[0])])
                      for puzzle_id, rows in passing.items()}
            variants = {}
            for metric in boards.METRICS:
                leaders, personal_bests = {}, {}
                for puzzle_id, rows in scores.items():
                    best = boards.best_by(rows, lambda row: row.submission.entry.user, metric)
                    leaders[puzzle_id] = min(best.values(), key=lambda row: row.value(metric).mean_ns, default=None)
                    personal_bests[puzzle_id] = {member: row.value(metric) for member, row in best.items()}
                variants[metric] = dict(leaders=leaders, standings=boards.overall(personal_bests))
            return variants

        return board_response(request, "index.html", "_index_board.html", user, only, by,
                              (row[0] for rows in passing.values() for row in rows), build,
                              puzzles=puzzles, languages=boards.languages(session),
                              standings_anonymous=any(p.anonymous for p in puzzles))

    @app.get("/puzzles/{puzzle_id}")
    def puzzle_board(request: Request, puzzle_id: int, view: str = "pb", language: str = "", category: str = DEFAULT_CATEGORY,
                     by: str = "time", input: int | None = None, user: User = Depends(current_user),
                     session: Session = Depends(get_session)):
        puzzle = get_puzzle(session, puzzle_id)
        view = "entries" if view == "entries" else "pb"
        only = board_filter(language, category)
        by = by if by in boards.METRICS else "time"
        timed = puzzle.timed_inputs
        tab = next((i for i in timed if i.id == input), None) if len(timed) > 1 else None
        passing = boards.passing_submissions(session, puzzle, settings.runs)
        timeouts = boards.timed_out_submissions(session, puzzle, settings.runs)

        def build(choice):
            scored = boards.score_passing([row for row in passing if choice is not None and choice.matches(row[0])])
            timed_out = [row for row in timeouts if choice is not None and choice.matches(row.submission)]
            return {metric: dict(panels=boards.puzzle_input_boards(scored, puzzle, view, metric), timed_out=timed_out)
                    for metric in boards.METRICS}

        candidates = [*(row[0] for row in passing), *(row.submission for row in timeouts)]
        return board_response(request, "puzzle.html", "_puzzle_boards.html", user, only, by, candidates, build,
                              puzzle=puzzle, view=view, languages=boards.languages(session, puzzle), timed=timed, tab=tab,
                              limits=puzzle_limits(puzzle), sizes={i.id: input_size(i) for i in puzzle.inputs})

    def puzzle_limits(puzzle: Puzzle) -> dict:
        """The limits that apply to a puzzle: its own, else the site defaults (None: the worker's)."""
        return {"runs": puzzle.runs or settings.runs,
                "warmup": puzzle.warmup if puzzle.warmup is not None else settings.warmup,
                "timeout": puzzle.timeout_seconds, "build_timeout": puzzle.build_timeout_seconds}

    def input_size(row: PuzzleInput) -> int | None:
        path = storage.input_files(row.id)[0]
        return path.stat().st_size if path.is_file() else None

    @app.get("/submit")
    def legacy_submit_form(puzzle: int | None = None, entry: str = ""):
        target = "/" if puzzle is None else f"/puzzles/{puzzle}/submit"
        if puzzle is not None and entry:
            target += f"?entry={quote(entry, safe='')}"
        return RedirectResponse(target, status_code=303)

    @app.get("/puzzles/{puzzle_id}/submit")
    def submit_form(request: Request, puzzle_id: int, entry: str = "",
                    user: User = Depends(current_user), session: Session = Depends(get_session)):
        return render(request, "submit.html", user, puzzle=get_puzzle(session, puzzle_id), entry=entry, error=None)

    @app.post("/submit", include_in_schema=False)
    @app.post("/puzzles/{puzzle_id:int}/submit")
    async def submit(request: Request, user: User = Depends(current_user), session: Session = Depends(get_session)):
        length = int(request.headers.get("content-length") or 0)
        if length > settings.max_upload_mib << 20:
            raise HTTPException(413, f"upload larger than {settings.max_upload_mib} MiB")
        form = await request.form(max_files=settings.max_files + 1, max_fields=50)
        puzzle_id = request.path_params.get("puzzle_id")
        if puzzle_id is None:
            # Previously opened forms send the puzzle in the multipart body.
            try:
                puzzle_id = int(str(form.get("puzzle", "")))
            except ValueError:
                return PlainTextResponse("Choose a puzzle.", status_code=400)
        puzzle = get_puzzle(session, puzzle_id)
        entry_name = str(form.get("entry", "")).strip().lower()
        archive = form.get("archive")
        folder = [f for f in form.getlist("folder") if isinstance(f, UploadFile) and f.filename]
        # A single archive picked as a file (rather than in the archive field) is unpacked all the same.
        if not (isinstance(archive, UploadFile) and archive.filename) and len(folder) == 1 \
                and "/" not in folder[0].filename and folder[0].filename.lower().endswith(ARCHIVE_SUFFIXES):
            archive, folder = folder[0], []
        limits = Limits.from_settings(settings)

        def fail(message, status=400):
            return render(request, "submit.html", user, status_code=status, puzzle=puzzle,
                          entry=entry_name, error=message)

        try:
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
                    raise UploadError("choose a folder, an archive or your project files")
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
        response = render(request, "submission.html", user, new=new, same=[s for s in same.split(",") if s],
                          **submission_context(session, submission, user))
        response.headers["Cache-Control"] = "no-store"
        return response

    def active_job(submission) -> Job | None:
        """The job to show progress for: the running one, else the next waiting, else the newest."""
        jobs = sorted(submission.jobs, key=lambda j: j.id)
        return next((j for j in jobs if j.state == "running"), None) \
            or next((j for j in jobs if j.state in BUSY_STATES), None) or (jobs[-1] if jobs else None)

    def can_rerun(submission: Submission) -> bool:
        states = {job.state for job in submission.jobs}
        return bool(states & {"done", "failed"}) and not (states & BUSY_STATES)

    def output_is_private(result) -> bool:
        return result is not None and (result.job.private_output or result.job.input.private)

    def submission_context(session, submission, user):
        entry = submission.entry
        visible = can_view_source(user, entry)
        found = boards.outcomes(submission, settings.runs)
        timed = [o for o in found if o.input.timed]
        overall = next((s for s in boards.scored_submissions(session, entry.puzzle, settings.runs)
                        if s.submission.id == submission.id), None)
        job = active_job(submission)
        waiting = [j for j in submission.jobs if j.state in BUSY_STATES]
        result = boards.headline_result(submission, settings.runs)
        private_output = output_is_private(result)
        private_log = private_output or (result is not None and result.job.private_log)
        measured = [o for o in found if o.result is not None
                    and (user.is_admin or o.status == "ok" or not output_is_private(o.result))]
        verification_failures = []
        if visible:
            for outcome in found:
                if outcome.result is None or (not user.is_admin and output_is_private(outcome.result)):
                    continue
                verification = (outcome.result.report or {}).get("verification")
                if isinstance(verification, dict) and verification.get("status") not in (None, "ok"):
                    verification_failures.append((outcome, verification))
        return dict(submission=submission, entry=entry, result=result,
                    outcomes=found, measured=measured, overall=overall, status=boards.overall_status(found),
                    verification_failures=verification_failures,
                    score=timed[0].time if len(timed) == 1 else None,
                    memory=timed[0].memory if len(timed) == 1 else None,
                    visible=visible, files=storage.list_files(submission.tree_hash) if visible else [],
                    show_output=user.is_admin or not private_output, show_log=user.is_admin or not private_log,
                    can_delete=can_delete(user, entry), can_rerun=user.is_admin and can_rerun(submission),
                    stale=boards.result_is_stale(submission),
                    job=job, busy=bool(waiting), jobs_left=len(waiting))

    @app.get("/submissions/{submission_id}/events")
    async def submission_events(request: Request, submission_id: int):
        def snapshot(previous=None):
            with app.state.sessionmaker() as session:
                if previous is None:
                    user = current_user(request, session)
                submission = session.get(Submission, submission_id)
                if submission is None:
                    if previous is None:
                        raise HTTPException(404)
                    return None, "<p>This submission is no longer available.</p>", False
                jobs = sorted(submission.jobs, key=lambda j: j.id)
                progress_state = tuple((j.id, j.state, j.worker, j.progress) for j in jobs)
                privacy = tuple((j.id, j.private_output, j.private_log, j.input.private) for j in jobs)
                state = progress_state, privacy
                if state == previous:
                    return state, None, True
                if previous is not None:
                    try:
                        user = current_user(request, session)
                    except (LoginRequired, HTTPException):
                        return None, "<p>Reload this page to sign in again.</p>", False
                waiting = [j for j in submission.jobs if j.state in BUSY_STATES]
                if waiting and previous is not None and previous[1] == privacy:
                    finished = [(job_id, status) for job_id, status, _, _ in progress_state if status not in BUSY_STATES]
                    previous_finished = [(job_id, status) for job_id, status, _, _ in previous[0]
                                         if status not in BUSY_STATES]
                    if finished == previous_finished:
                        progress = render(request, "_submission_progress.html", user, submission=submission,
                                          job=active_job(submission), jobs_left=len(waiting)).body.decode()
                        return state, f'<hx-partial hx-target="#submission-progress">{progress}</hx-partial>', True
                context = submission_context(session, submission, user)
                html = render(request, "_submission_status.html", user, **context).body.decode()
                if user.is_admin:
                    report = render(request, "_submission_report.html", user, **context).body.decode()
                    html += f'<hx-partial hx-target="#submission-report-content">{report}</hx-partial>'
                return state, html, context["busy"]

        return await stream_events(snapshot, interval=1)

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
                      can_delete=can_delete(user, entry),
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

    def can_delete(user: User, entry: Entry) -> bool:
        return user.is_admin or entry.user_id == user.id

    def delete_submission(session: Session, submission: Submission, actor: User) -> Entry | None:
        """Remove a version with its jobs, results and samples. Returns the entry if it still exists."""
        entry, tree = submission.entry, submission.tree_hash
        session.add(SubmissionActivity.for_submission(submission, "Deleted", actor.login))
        for job in submission.jobs:
            if job.result is not None:
                for sample in job.result.samples:
                    session.delete(sample)
                session.delete(job.result)
            session.delete(job)  # a worker still running it loses its lease and stops
        session.delete(submission)
        session.flush()
        remaining = session.scalar(select(Submission.id).where(Submission.entry_id == entry.id).limit(1))
        if remaining is None:
            session.delete(entry)
            entry = None
        if session.scalar(select(Submission.id).where(Submission.tree_hash == tree).limit(1)) is None:
            storage.blob_path(tree).unlink(missing_ok=True)
        session.commit()
        return entry

    @app.post("/submissions/{submission_id}/delete")
    def submission_delete(submission_id: int, user: User = Depends(current_user),
                          session: Session = Depends(get_session)):
        submission = session.get(Submission, submission_id)
        if submission is None or not can_delete(user, submission.entry):
            raise HTTPException(404)
        entry = delete_submission(session, submission, user)
        return RedirectResponse(f"/entries/{entry.id}" if entry else "/me", status_code=303)

    @app.post("/entries/{entry_id}/delete")
    def entry_delete(entry_id: int, user: User = Depends(current_user), session: Session = Depends(get_session)):
        entry = session.get(Entry, entry_id)
        if entry is None or not can_delete(user, entry):
            raise HTTPException(404)
        for submission in list(entry.submissions):
            if delete_submission(session, submission, user) is None:
                break
        return RedirectResponse("/me", status_code=303)

    @app.get("/users/{login}")
    def user_profile(request: Request, login: str, user: User = Depends(current_user),
                     session: Session = Depends(get_session)):
        member = session.scalar(select(User).where(User.login == login))
        own = member is not None and member.id == user.id
        if member is None or not (member.profile_public or own or user.is_admin):
            raise HTTPException(404, "no such profile, or it's private")
        puzzles = puzzle_list(session)
        standings_anonymous = any(p.anonymous for p in puzzles)
        profile = profiles.build(session, member, settings.runs, include_anonymous=own or user.is_admin,
                                 standings_visible=own or user.is_admin or not standings_anonymous)
        return render(request, "profile.html", user, profile=profile, member=member, own=own,
                      standings_anonymous=standings_anonymous)

    @app.post("/me/profile")
    async def profile_visibility(request: Request, user: User = Depends(current_user),
                                 session: Session = Depends(get_session)):
        member = session.get(User, user.id)
        member.profile_public = (await request.form()).get("public") == "1"
        session.commit()
        return RedirectResponse(f"/users/{quote(member.login, safe='')}", status_code=303)

    @app.get("/me")
    def my_entries(request: Request, user: User = Depends(current_user), session: Session = Depends(get_session)):
        def version_status(submission, outcome):
            job = active_job(submission)
            if job is not None and job.state in BUSY_STATES:
                return job.state
            latest_by_input = {j.input_id: j for j in sorted(submission.jobs, key=lambda j: j.id)}
            if any(j.state == "failed" for j in latest_by_input.values()):
                return "failed"
            return outcome

        entries = session.scalars(select(Entry).where(Entry.user_id == user.id)
                                  .join(Puzzle).order_by(Entry.name)).all()
        entries = sorted(entries, key=lambda e: e.puzzle.sort_key)
        histories = {entry.id: boards.pb_history(entry, settings.runs) for entry in entries}
        return render(request, "me.html", user, entries=entries,
                      best={entry_id: min((score for _, score, _, _ in history if score),
                                          key=lambda score: score.mean_ns, default=None)
                            for entry_id, history in histories.items()},
                      versions={entry_id: [(submission, version_status(submission, status))
                                           for submission, _, _, status in reversed(history)]
                                for entry_id, history in histories.items()})

    # --- admin ---

    def admin_live_context(session):
        jobs = session.scalars(select(Job).where(Job.state.in_(BUSY_STATES))
                               .order_by(Job.created_at)).all()
        recent = session.scalars(select(Job).where(Job.state.in_(("done", "failed")))
                                 .order_by(Job.finished_at.desc()).limit(20)).all()
        workers = session.scalars(select(Worker).order_by(Worker.name)).all()
        return dict(jobs=jobs, recent=recent, workers=workers,
                    online_seconds=settings.worker_online_seconds, now=now())

    @app.get("/admin")
    def admin(request: Request, user: User = Depends(require_admin), session: Session = Depends(get_session)):
        puzzles = puzzle_list(session)
        users = session.scalars(select(User).order_by(User.login)).all()
        return render(request, "admin.html", user, puzzles=puzzles, users=users, error=None, new_key=None,
                      **admin_live_context(session))

    def admin_logs_context(session):
        events = session.scalars(select(SubmissionActivity).order_by(SubmissionActivity.id.desc()).limit(100)).all()
        return dict(events=events)

    @app.get("/admin/logs")
    def admin_logs(request: Request, user: User = Depends(require_admin), session: Session = Depends(get_session)):
        return render(request, "admin_logs.html", user, **admin_logs_context(session))

    @app.get("/admin/events")
    async def admin_events(request: Request):
        return await stream_admin(request, "_admin_live.html", admin_live_context)

    @app.get("/admin/logs/events")
    async def admin_log_events(request: Request):
        return await stream_admin(request, "_admin_log_rows.html", admin_logs_context)

    async def stream_admin(request, template, load_context):
        def snapshot(previous=None):
            with app.state.sessionmaker() as session:
                try:
                    user = require_admin(current_user(request, session))
                except (LoginRequired, HTTPException):
                    if previous is None:
                        raise
                    return None, "<p>Reload this page to sign in again.</p>", False
                html = render(request, template, user, **load_context(session)).body.decode()
                return html, html if html != previous else None, True

        return await stream_events(snapshot, interval=3)

    def show_key(request, user, session, member: User, key: str):
        """Re-render the admin page with a one-time key notice."""
        page = admin(request, user, session)
        page.context["new_key"] = (member, key)
        return templates.TemplateResponse(request, "admin.html", page.context)

    @app.post("/admin/users")
    async def admin_create_user(request: Request, user: User = Depends(require_admin),
                                session: Session = Depends(get_session)):
        form = await request.form()
        login = str(form.get("login") or "").strip()
        if not LOGIN.match(login):
            raise HTTPException(400, "name: letters, digits, '-' or '_', up to 39 characters")
        if session.scalar(select(User).where(User.login == login)) is not None:
            raise HTTPException(409, f"user {login!r} already exists")
        member = User(login=login, display_name=str(form.get("display_name") or "").strip()[:200] or None,
                      is_admin=form.get("admin") == "1")
        session.add(member)
        session.flush()
        return show_key(request, user, session, member, issue_key(session, member))

    @app.post("/admin/users/{user_id}/key")
    def admin_reset_key(request: Request, user_id: int, user: User = Depends(require_admin),
                        session: Session = Depends(get_session)):
        member = session.get(User, user_id)
        if member is None:
            raise HTTPException(404)
        return show_key(request, user, session, member, issue_key(session, member))

    @app.post("/admin/users/{user_id}/delete")
    def admin_delete_user(user_id: int, user: User = Depends(require_admin), session: Session = Depends(get_session)):
        """Remove a user with all their entries, versions, jobs and results, and sign them out."""
        member = session.get(User, user_id)
        if member is None:
            raise HTTPException(404)
        if member.id == user.id:
            raise HTTPException(400, "can't delete yourself")
        for entry in session.scalars(select(Entry).where(Entry.user_id == member.id)).all():
            for submission in list(entry.submissions):
                delete_submission(session, submission, user)
        session.execute(delete(LoginSession).where(LoginSession.user_id == member.id))
        session.delete(member)
        session.commit()
        return RedirectResponse("/admin", status_code=303)

    @app.post("/admin/users/{user_id}/disabled")
    async def admin_disable_user(request: Request, user_id: int, user: User = Depends(require_admin),
                                 session: Session = Depends(get_session)):
        member = session.get(User, user_id)
        if member is None or member.id == user.id:
            raise HTTPException(400, "can't disable yourself")
        member.disabled = (await request.form()).get("disabled") == "1"
        if member.disabled:
            issue_key(session, member)  # revoke the old key and sessions; re-enabling needs a new key
        session.commit()
        return RedirectResponse("/admin", status_code=303)

    @app.post("/admin/puzzles/{puzzle_id}/anonymous")
    async def admin_puzzle_anonymous(request: Request, puzzle_id: int, user: User = Depends(require_admin),
                                     session: Session = Depends(get_session)):
        puzzle = get_puzzle(session, puzzle_id)
        puzzle.anonymous = (await request.form()).get("anonymous") == "1"
        session.commit()
        return RedirectResponse("/admin", status_code=303)

    async def read_answer(form) -> bytes | None:
        """Expected answer from the file field or the text field; None if neither was given."""
        expected_file = form.get("expected")
        if isinstance(expected_file, UploadFile) and expected_file.filename:
            expected = await expected_file.read()
        else:
            expected = str(form.get("expected_text") or "").strip().encode()
        if not expected.strip():
            return None
        return expected if expected.endswith(b"\n") else expected + b"\n"

    def store_input(session, row: PuzzleInput, data: bytes | None, expected: bytes | None) -> None:
        """Write a new input and/or answer for a row, keeping whichever part wasn't given."""
        session.flush()
        input_file, expected_file = storage.input_files(row.id)
        if data is None:
            data = input_file.read_bytes()
        if expected is None:
            expected = expected_file.read_bytes()
        input_path, expected_path = storage.save_input(row.id, data, expected)
        # Recorded for reference only; files are always looked up by id (Storage.input_files).
        row.input_path, row.expected_path = str(input_path), str(expected_path)
        row.input_sha256 = hashlib.sha256(data).hexdigest()
        row.expected_sha256 = hashlib.sha256(expected).hexdigest()

    async def uploaded(form, field) -> bytes | None:
        value = form.get(field)
        if isinstance(value, UploadFile) and value.filename:
            data = await value.read()
            if not data:
                raise HTTPException(400, f"{field} file is empty")
            return data
        return None

    def check_title(session, title: str, puzzle: Puzzle | None = None) -> str:
        if not title or len(title) > 100:
            raise HTTPException(400, "title must be 1-100 characters")
        clash = session.scalar(select(Puzzle).where(Puzzle.title == title))
        if clash is not None and clash is not puzzle:
            raise HTTPException(409, f"a puzzle titled {title!r} already exists")
        return title

    def input_summary(row: PuzzleInput | None) -> dict | None:
        if row is None:
            return None
        input_file, expected_file = storage.input_files(row.id)
        if not input_file.is_file():
            return None
        data, expected = input_file.read_bytes(), expected_file.read_bytes()
        text = data.decode(errors="replace")
        lines = text.splitlines()
        preview = [line[:120] + ("…" if len(line) > 120 else "") for line in lines[:5]]
        return {"row": row, "bytes": len(data), "lines": len(lines), "preview": preview,
                "more_lines": max(0, len(lines) - 5), "crlf": b"\r\n" in data,
                "expected": expected.decode(errors="replace").rstrip("\n")}

    def number(form, key: str, low, high, kind=int):
        """An optional numeric form field: blank means None (use the default)."""
        raw = str(form.get(key) or "").strip()
        if not raw:
            return None
        try:
            value = kind(raw)
        except ValueError:
            raise HTTPException(400, f"{key.replace('_', ' ')} must be a number") from None
        if not low <= value <= high:
            raise HTTPException(400, f"{key.replace('_', ' ')} must be from {low} to {high}")
        return value

    def input_fields(form, row: PuzzleInput) -> None:
        if "name" in form:
            row.name = str(form.get("name") or "").strip()[:40] or None
        if "note" in form:
            row.note = str(form.get("note") or "").strip()[:200] or None
        if "private" in form:
            row.private = form.get("private") == "1"
        if form.get("kind") in ("official", "generality"):
            row.kind = str(form.get("kind"))

    def queue_input(session, puzzle: Puzzle, row: PuzzleInput) -> int:
        """Run every version of the puzzle on one input (after adding it or changing its role)."""
        busy = {(j.submission_id, j.input_id) for j in session.scalars(
            select(Job).where(Job.state.in_(("held", "queued", "running"))))}
        count = 0
        for submission in session.scalars(select(Submission).join(Entry).where(Entry.puzzle_id == puzzle.id)):
            if (submission.id, row.id) not in busy:
                queue_jobs(session, submission, [row], "rerun")
                count += 1
        session.flush()
        release_held(session, settings.max_queued_per_user)
        return count

    def delete_jobs(session, jobs) -> None:
        for job in jobs:
            if job.result is not None:
                for sample in job.result.samples:
                    session.delete(sample)
                session.delete(job.result)
            session.delete(job)

    def get_input(session, puzzle: Puzzle, input_id: int) -> PuzzleInput:
        row = session.get(PuzzleInput, input_id)
        if row is None or row.puzzle_id != puzzle.id:
            raise HTTPException(404, "no such input")
        return row

    def apply_limits(form, puzzle: Puzzle) -> None:
        if "runs" not in form:  # the limits fields come together
            return
        puzzle.runs = number(form, "runs", 1, 100)
        puzzle.warmup = number(form, "warmup", 0, 50)
        puzzle.timeout_seconds = number(form, "timeout_seconds", 1, 3600, float)
        puzzle.build_timeout_seconds = number(form, "build_timeout_seconds", 10, 7200)
        if (puzzle.runs or settings.runs) + (puzzle.warmup if puzzle.warmup is not None else settings.warmup) > 100:
            raise HTTPException(400, "runs plus warm-up runs can be at most 100")

    @app.get("/admin/puzzles/new")
    def admin_new_puzzle_form(request: Request, user: User = Depends(require_admin)):
        return render(request, "admin_new_puzzle.html", user, defaults=settings)

    @app.post("/admin/puzzles")
    async def admin_create_puzzle(request: Request, user: User = Depends(require_admin),
                                  session: Session = Depends(get_session)):
        form = await request.form()
        puzzle = Puzzle(title=check_title(session, str(form.get("title") or "").strip()),
                        subtitle=str(form.get("subtitle") or "").strip()[:200] or None,
                        description=str(form.get("description") or "").strip() or None,
                        anonymous=form.get("anonymous") == "1")
        apply_limits(form, puzzle)
        session.add(puzzle)
        data, expected = await uploaded(form, "input"), await read_answer(form)
        if (data is None) != (expected is None):
            raise HTTPException(400, "give both the input and the expected answer, or neither")
        if data is not None:
            row = PuzzleInput(puzzle=puzzle, kind="official", input_path="", expected_path="", position=0,
                              private=form.get("input_private") == "1",
                              name=str(form.get("input_name") or "").strip()[:40] or None)
            session.add(row)
            store_input(session, row, data, expected)
        session.commit()
        return RedirectResponse(f"/admin/puzzles/{puzzle.id}", status_code=303)

    @app.get("/admin/puzzles/{puzzle_id}")
    def admin_edit_puzzle_form(request: Request, puzzle_id: int, user: User = Depends(require_admin),
                               session: Session = Depends(get_session)):
        puzzle = get_puzzle(session, puzzle_id)
        submissions = session.scalar(select(func.count(Submission.id)).join(Entry).where(Entry.puzzle_id == puzzle.id))
        stale = sum(1 for s in session.scalars(select(Submission).join(Entry).where(Entry.puzzle_id == puzzle.id))
                    if boards.result_is_stale(s))
        return render(request, "admin_puzzle.html", user, puzzle=puzzle,
                      inputs=[(row, input_summary(row)) for row in puzzle.inputs],
                      submissions=submissions, stale=stale, defaults=settings)

    @app.post("/admin/puzzles/{puzzle_id}")
    async def admin_edit_puzzle(request: Request, puzzle_id: int, user: User = Depends(require_admin),
                                session: Session = Depends(get_session)):
        puzzle = get_puzzle(session, puzzle_id)
        form = await request.form()
        if "title" in form:
            puzzle.title = check_title(session, str(form.get("title") or "").strip(), puzzle)
        if "subtitle" in form:
            puzzle.subtitle = str(form.get("subtitle") or "").strip()[:200] or None
        if "description" in form:
            puzzle.description = str(form.get("description") or "").strip() or None
        if "anonymous" in form:
            puzzle.anonymous = form.get("anonymous") == "1"
        apply_limits(form, puzzle)
        data, expected = await uploaded(form, "input"), await read_answer(form)
        if data is not None or expected is not None:  # replace the first timed input
            row = next(iter(puzzle.timed_inputs), None)
            if row is None:
                if data is None or expected is None:
                    raise HTTPException(400, "the first input needs both the input and the answer")
                row = PuzzleInput(puzzle=puzzle, kind="official", input_path="", expected_path="", position=0)
                session.add(row)
            store_input(session, row, data, expected)
        session.commit()
        return RedirectResponse(f"/admin/puzzles/{puzzle.id}", status_code=303)

    async def add_input(request: Request, puzzle: Puzzle, session, kind: str):
        form = await request.form()
        data, expected = await uploaded(form, "input"), await read_answer(form)
        if data is None or expected is None:
            raise HTTPException(400, "an input needs both the input file and the answer")
        position = max((i.position or 0 for i in puzzle.inputs), default=-1) + 1
        row = PuzzleInput(puzzle=puzzle, kind=kind, input_path="", expected_path="", position=position)
        input_fields(form, row)
        session.add(row)
        store_input(session, row, data, expected)
        session.flush()
        queue_input(session, puzzle, row)
        session.commit()
        return RedirectResponse(f"/admin/puzzles/{puzzle.id}", status_code=303)

    @app.post("/admin/puzzles/{puzzle_id}/inputs")
    async def admin_add_input(request: Request, puzzle_id: int, user: User = Depends(require_admin),
                              session: Session = Depends(get_session)):
        return await add_input(request, get_puzzle(session, puzzle_id), session, "official")

    @app.post("/admin/puzzles/{puzzle_id}/generality")
    async def admin_add_generality(request: Request, puzzle_id: int, user: User = Depends(require_admin),
                                   session: Session = Depends(get_session)):
        return await add_input(request, get_puzzle(session, puzzle_id), session, "generality")

    @app.post("/admin/puzzles/{puzzle_id}/inputs/{input_id}")
    async def admin_edit_input(request: Request, puzzle_id: int, input_id: int, user: User = Depends(require_admin),
                               session: Session = Depends(get_session)):
        puzzle = get_puzzle(session, puzzle_id)
        row = get_input(session, puzzle, input_id)
        form = await request.form()
        was_timed = row.timed
        was_private = row.private
        input_fields(form, row)
        if row.private and not was_private:
            session.execute(update(Job).where(Job.input_id == row.id).values(private_output=True))
            # Existing worker logs may be shared across inputs from an earlier batch.
            puzzle_submissions = select(Submission.id).join(Entry).where(Entry.puzzle_id == puzzle.id)
            session.execute(update(Job).where(Job.submission_id.in_(puzzle_submissions)).values(private_log=True))
        data, expected = await uploaded(form, "input"), await read_answer(form)
        if data is not None or expected is not None:
            store_input(session, row, data, expected)
        session.flush()
        if row.timed != was_timed:
            queue_input(session, puzzle, row)  # a check-only result has no timings, and vice versa
        session.commit()
        return RedirectResponse(f"/admin/puzzles/{puzzle.id}", status_code=303)

    @app.post("/admin/puzzles/{puzzle_id}/inputs/{input_id}/move")
    async def admin_move_input(request: Request, puzzle_id: int, input_id: int, user: User = Depends(require_admin),
                               session: Session = Depends(get_session)):
        puzzle = get_puzzle(session, puzzle_id)
        row = get_input(session, puzzle, input_id)
        direction = (await request.form()).get("direction")
        if direction not in ("up", "down"):
            raise HTTPException(400, "choose up or down")
        inputs = list(puzzle.inputs)
        position = inputs.index(row)
        neighbor = position + (-1 if direction == "up" else 1)
        if 0 <= neighbor < len(inputs):
            inputs[position], inputs[neighbor] = inputs[neighbor], inputs[position]
            positions = {item.id: index for index, item in enumerate(inputs)}
            session.execute(update(PuzzleInput).where(PuzzleInput.id.in_(positions))
                            .values(position=case(positions, value=PuzzleInput.id)))
            session.commit()
        return RedirectResponse(f"/admin/puzzles/{puzzle.id}#input-{row.id}", status_code=303)

    @app.post("/admin/puzzles/{puzzle_id}/inputs/{input_id}/rerun")
    def admin_rerun_input(puzzle_id: int, input_id: int, user: User = Depends(require_admin),
                          session: Session = Depends(get_session)):
        puzzle = get_puzzle(session, puzzle_id)
        queue_input(session, puzzle, get_input(session, puzzle, input_id))
        session.commit()
        return RedirectResponse(f"/admin/puzzles/{puzzle.id}", status_code=303)

    @app.post("/admin/puzzles/{puzzle_id}/inputs/{input_id}/delete")
    def admin_delete_input(puzzle_id: int, input_id: int, user: User = Depends(require_admin),
                           session: Session = Depends(get_session)):
        puzzle = get_puzzle(session, puzzle_id)
        row = get_input(session, puzzle, input_id)
        delete_jobs(session, session.scalars(select(Job).where(Job.input_id == row.id)).all())
        session.delete(row)
        session.commit()
        shutil.rmtree(storage.input_dir(input_id), ignore_errors=True)
        return RedirectResponse(f"/admin/puzzles/{puzzle.id}", status_code=303)

    @app.post("/admin/puzzles/{puzzle_id}/rerun")
    def admin_rerun_puzzle(puzzle_id: int, user: User = Depends(require_admin),
                           session: Session = Depends(get_session)):
        puzzle = get_puzzle(session, puzzle_id)
        if not puzzle.timed_inputs:
            raise HTTPException(400, "this puzzle has no timed input")
        busy = {job.submission_id for job in session.scalars(
            select(Job).where(Job.state.in_(("held", "queued", "running"))))}
        for submission in session.scalars(select(Submission).join(Entry).where(Entry.puzzle_id == puzzle.id)):
            if submission.id not in busy:
                queue_jobs(session, submission, puzzle.inputs, "rerun", state="queued")
        session.commit()
        return RedirectResponse(f"/admin/puzzles/{puzzle.id}", status_code=303)

    @app.post("/admin/submissions/{submission_id}/rerun")
    def admin_rerun(submission_id: int, user: User = Depends(require_admin),
                    session: Session = Depends(get_session)):
        submission = session.get(Submission, submission_id)
        if submission is None:
            raise HTTPException(404)
        if not can_rerun(submission):
            raise HTTPException(409, "A run must finish before this submission can be rerun.")
        queue_jobs(session, submission, submission.entry.puzzle.inputs, "rerun", state="queued")
        session.commit()
        return RedirectResponse(f"/submissions/{submission_id}", status_code=303)

    return app
