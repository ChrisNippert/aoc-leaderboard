# aoc-leaderboard design

Status: draft for review (2026-12-17).

A submission portal, job queue, results store and leaderboard for the 2026
Advent of Code optimization competition. Benchmarks run on
[prog-bench](../../prog-bench) workers. prog-bench only runs jobs and writes
`result.json`. Everything else lives in this repo: accounts, storage,
scoring, analysis and display.

## Components

```
            internet
               │
   ┌───────────▼───────────┐
   │ auth proxy (separate) │  invite-only sign-in, e.g. oauth2-proxy
   └───────────┬───────────┘  adds X-Forwarded-User / -Email
               │ localhost only
   ┌───────────▼───────────┐        ┌──────────────────────┐
   │ web app (FastAPI +    │◄──────►│ database (SQLite →   │
   │ Jinja + htmx)         │        │ Postgres if needed)  │
   └───────────┬───────────┘        └──────────▲───────────┘
               │ enqueue job                   │ results
   ┌───────────▼───────────┐                   │
   │ worker API (localhost)├───────────────────┘
   └───────────▲───────────┘
               │ ssh -L tunnel, opened by the worker
   ┌───────────┴───────────┐
   │ runner (home server,  │  pulls jobs, runs `bench`, pushes result.json
   │ KVM, behind NAT)      │
   └───────────────────────┘
```

The web app and worker API run on a cloud host. The runner runs on the home
server, which can reach the cloud over SSH but not the other way around. See
[deploy.md](deploy.md).

1. **Auth proxy**: not part of this app. It handles sign-in and the invite
   list, then forwards authorized requests with an identity header.
2. **Web app**: submission portal, leaderboard, run details and admin pages.
3. **Worker API**: a separate localhost-only app on the cloud host, with
   claim, download, heartbeat and result endpoints. Jobs are leased and
   requeued if heartbeats stop.
4. **Runner**: runs on the home server. It pulls jobs through an SSH tunnel,
   calls prog-bench, and pushes the raw report back. It never computes scores
   and keeps no database.
5. **Database and blob storage**: the single source of truth for scoring
   and analysis.

## Auth model

- The app listens only on `127.0.0.1` or a Unix socket, so the proxy is the
  only way in.
- It reads the identity from a configured header (default `X-Forwarded-Email`)
  and creates a user on first sight.
- Invites are managed in the proxy's allowlist. Admin status is an
  `is_admin` flag in the app.
- A shared secret header from the proxy is optional defense in depth.
- Proxy: oauth2-proxy with the GitHub provider. Invites are an allowlist of
  GitHub usernames (or a GitHub org or team). The app keys users by their
  GitHub login from `X-Forwarded-User`, and can also read
  `X-Forwarded-Preferred-Username` and `X-Forwarded-Email`.

## Data model (first cut)

| Table | Key fields |
|---|---|
| `users` | id, external_id (proxy identity), display_name, is_admin, created_at |
| `puzzles` | title (unique, e.g. "1-1"), subtitle, open_at |
| `puzzle_inputs` | puzzle_id, kind (official / generality), input and expected paths and sha256 (private) |
| `toolchains` | id, name, language, image_digest (rootfs sha256), notes |
| `entries` | id, user_id, day, part, name (e.g. "my-solution"), source_public (default false), created_at. Unique on (user, day, part, name) |
| `submissions` | id, entry_id, version (1, 2, … per entry), tree_hash, source_blob, prepare_script, run_path, manifest_blob, created_at, status. Unique on (entry, tree_hash) |
| `jobs` | id, submission_id, kind (official / generality / rerun), input_id, state (queued/running/done/failed), worker, claimed_at, finished_at, bench_args |
| `results` | job_id, status, raw_report (JSON, stored verbatim), rootfs/kernel/vmm digests, guest resources, started_at, finished_at |
| `samples` | result_id, phase (verification/warmup/measured), idx, status, wall_time_ns, user_ns, sys_ns, max_rss_kib, host_wall_ns |

The full `result.json` is always kept. `samples` is a denormalized copy for
fast queries. Scores are **derived**, not stored as the truth: recompute them
from samples so scoring rule changes don't need reruns.

## Submission flow

1. The user uploads a whole project folder (a `.tar.gz` or `.zip`, or a
   folder upload in the browser) for a day and part, under an entry name.
   The folder contains the build script (`prepare.sh`) and produces the run
   launcher. A small `submission.toml` at the root names them:
   ```toml
   prepare = "prepare.sh"   # Bash build script, gets src/deps/out paths
   run = "run"              # launcher inside the prepared bundle
   ```
   Defaults are `prepare.sh` and `run`, so the file is optional.
2. The app unpacks the archive into a sandboxed temp dir, rejecting symlinks,
   absolute paths, `..` and oversized trees. It then runs prog-bench's
   `fetch_manifest.discover_manifest` on the tree to generate
   `dependencies.toml` (npm, Cargo, NuGet, PyPI from lockfiles). That module
   never runs project code, so it is safe on the web host. Users can add a
   `downloads.toml` with `apt`, `oci` and `[[files]]` extras. The app stores
   the generated manifest with the submission and shows it to the user.
3. **Deduplication and versioning**: compute `tree_hash`, a sha256 over the
   sorted list of (relative path, mode, sha256 of contents), ignoring
   generated dirs (`target/`, `node_modules/`, `.git/`, `__pycache__/`).
   - The same tree_hash in the same entry is rejected as a duplicate; link
     to the existing version.
   - The same tree_hash in another of the user's entries for that problem
     gets a warning, with an option to cancel.
   - Otherwise the app creates the entry if it's new, then the next
     version: v1, v2, …
   - The source is stored once as a content-addressed blob keyed by
     tree_hash. Identical trees share storage, even across users.
3. The app enqueues an `official` job against the organizer's evaluation
   input, with `--runs 10 --warmup 2` (from competition config). The warmups and timed runs share one VM, each run isolated by the guest harness.
4. The runner runs `bench` in a fresh `--work-dir` on `/mnt/data`, captures
   stdout and stderr, and stores the report, or the stage failure message
   when no report was written.
5. The leaderboard updates from the derived scores.

Generality checks are extra jobs with `kind=generality` against other
official inputs. Admins trigger them, or they run for top entries.

## Scoring (computed in this app)

- Score μ is the mean of the measured `wall_time_ns` samples (n = 10).
- σ is the sample standard deviation (n − 1). This needs to be confirmed in
  the rules.
- A tie is |μ_A − μ_B| ≤ (σ_A + σ_B)/2. Display: rank by μ, and group
  adjacent entries that tie with their neighbor. The rules need to say how
  non-transitive ties render.
- Disqualified: any non-`ok` status in verification or measured runs, or a
  timeout.
- Scores are only comparable within the same image digest. If the worker
  image changes mid-competition, flag or rerun.

## Leaderboard model (speedrun style)

- **Main board, per day and part:** one row per user, showing their personal
  best (PB) across all entries and versions. Each row shows the entry name
  and version, μ ± σ, language, and the date set.
- **"All entries" toggle:** every user's best version of each named entry,
  so different approaches (for example, a Rust and a Zig attempt) can both
  appear.
- **Progression:** each entry has a version history with a chart of μ over
  versions, marking each time a new PB was set. Each user also gets a "PB
  history" feed across all problems.
- **Activity feed:** recent PBs and new records.
- **Overall standings:** aggregated across days. The formula is still to be
  decided, for example sum of ranks or points per day and part. Because
  scores are derived, the formula can change later.
- Only `ok` results with all n measured runs on the current image digest
  count toward boards.

## Source visibility

- Source is private by default. Each entry has a `source_public` toggle
  that only the owner can change. Admins can always view source, for
  disputes and generality checks.
- Timing data, the manifest, the language and the build/run file names are
  public.
- A possible later option is an admin switch that reveals all source after
  the competition ends.

## Pages

- Leaderboard: per day and part, PB board and all-entries view, plus overall
  standings. Filter by language and by category (human, AI assisted, AI, as
  disclosed in `submission.toml`); ranks are recomputed among the shown rows.
- Submission detail: status, μ, σ, per-run chart, rusage, host vs guest time,
  environment digests, build log, source (if visible).
- Entry page: version history and progression chart.
- My entries: list, resubmit new version, visibility toggle.
- Admin: puzzles and inputs, queue, rerun, disqualify, generality jobs, users.
- Raw export: CSV or JSON of samples for offline analysis.

## Gaps to raise in prog-bench

- **No report for fetch or prepare failures.** `tools/flow` prints
  `<stage> failed: ...` to stderr and exits 1 without writing
  `result.json`. A structured failure report would help the portal show
  build errors.
- **Build logs.** Users need the prepare stage's output to debug compile
  failures. Check whether the guest's log reaches the host.
- **Toolchains in the guest image.** See the planned `[image] packages`
  config.
- **Timeout.** Match `bench.toml` to the rules (30 or 60 s).

## Proposed layout

```
aoc-leaderboard/
  pyproject.toml          # uv-managed
  src/aoc_leaderboard/
    web/                  # FastAPI routes, templates, static
    runner/               # worker daemon wrapping prog-bench
    scoring.py            # pure functions over samples
    models.py, db.py      # SQLAlchemy + Alembic migrations
  tests/
  docs/
```

## Milestones

1. Skeleton: repo, config, DB models, migrations, proxy-header auth stub.
2. Runner: queue, a `bench` subprocess against the SHA-256 example,
   ingestion of `result.json`.
3. Submission upload, then the official job, then the result page.
4. Leaderboard and scoring.
5. Admin tools, generality jobs, export.
6. Deployment: auth proxy, systemd units, backups.

## Job scheduling

- Users can submit any number of times; there is no submission quota.
- The runner picks the next job **round robin across users**: a rotating
  cursor over users who have queued jobs, taking each user's oldest job.
  One heavy submitter can't starve everyone else.
- Optional cap: at most `max_queued_per_user` (5–10) jobs waiting per
  user. Extra uploads are stored but stay `held` until a slot frees up.
- Admin jobs (reruns, generality checks) use a separate priority lane, or
  an admin pseudo-user in the rotation.

## Overall standings

Computed for each user over the problems (day, part) they've completed, from
PBs:

- **Mean rank:** the average of the user's rank on each problem.
- **Mean speed ratio:** the average of `fastest_μ / user_μ`. 1.0 means
  fastest on everything; it can't go above 1.

A missing problem needs a rule: skip it, count it as last rank and ratio
0, or rank only users with at least k problems. Since standings are
derived, all of these can be offered as views.

## Admin

- Admins are users with `is_admin`, bootstrapped from config
  (`admin_users = ["<github-login>"]`).
- Admin pages: create puzzles (day, part, title, open time), upload the
  official input and expected output, add generality inputs, view the queue,
  rerun, disqualify, view any source.
- Inputs and expected outputs are private files under the data dir, never
  served to users.
- Seed data: the organizer's own inputs and answers for days 1–6.

## Decided

- Auth: GitHub through oauth2-proxy, with an invite allowlist.
- Submissions: whole project folder with build and run scripts. The
  manifest is generated by `fetch_manifest.py`.
- Resubmission: unlimited versions per named entry, deduplicated by tree
  hash. Boards show PBs, speedrun style.
- Scores are public. Source is private unless the owner toggles it on.
- Unlimited submissions, round-robin scheduling across users, with an
  optional cap on queued jobs per user.
- Overall standings: mean rank and mean speed ratio.
- Admin accounts manage puzzles and inputs.

## Open questions

- Where do generality inputs come from (participant-contributed)?
- Language label: proposed an optional `language` key in
  `submission.toml`, otherwise inferred from the manifest (cargo means
  Rust, npm means JavaScript, …), otherwise "other".
- How to score a problem a user hasn't completed, for overall standings.
