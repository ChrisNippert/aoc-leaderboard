# aoc-leaderboard

Submission portal, job queue, results store and speedrun-style leaderboard for
the 2026 Advent of Code optimization competition. Benchmarks run on
[prog-bench](../prog-bench) workers. See [docs/design.md](docs/design.md).

## Development

Everything can run on one machine. The cloud side (web app + worker API) reads
`AOC_LB_CONFIG`; the runner reads `AOC_RUNNER_CONFIG`.

```sh
cp config.example.toml config.toml   # admin_users, dev_user, [worker_tokens]
# runner.toml: api_url, worker, token (matching [worker_tokens]), bench_command

# Web app
AOC_LB_CONFIG=config.toml uv run uvicorn --factory aoc_leaderboard.web.app:create_app --host 100.81.17.105 --port 8000
# Worker API (localhost only)
AOC_LB_CONFIG=config.toml uv run uvicorn --factory aoc_leaderboard.worker_api:create_app --host 127.0.0.1 --port 9001
# Runner (needs KVM and an installed prog-bench worker)
AOC_RUNNER_CONFIG=runner.toml uv run python -m aoc_leaderboard.runner

uv run pytest
```

The runner holds an idle job claim open for up to 25 seconds. A `204 No Content`
response means the wait expired without a job.

With a recipe-capable prog-bench installation, timed and check-only inputs can
share one build. Each input has its own execution count and result. The
leaderboard separates the configured warm-up runs from the measured runs in
each recipe report. Older harnesses use their original command-line options.

The schema is created with `create_all` (no migrations yet). After a model
change in development, move `data/leaderboard.db` aside and restart.

`src/aoc_leaderboard/vendor/fetch_manifest.py` is copied from prog-bench.
Refresh it with `scripts/vendor-fetch-manifest`.

## Deployment

The web app and worker API run on a cloud host. The runner runs on the
benchmark machine and pulls jobs through an SSH tunnel it opens itself. See
[docs/deploy.md](docs/deploy.md).

## Submission layout

A project folder or archive with:

- `prepare.sh`: build script, run with Bash as root in an offline VM. The source
  directory is `$SOURCE_DIR`, fetched dependencies are in `$DEPS_DIR`,
  and the writable project copy is `$OUTPUT_DIR`, which is also the working
  directory. Both scripts and inline `prepare` commands receive these environment
  variables.
  Packages installed during preparation persist into the timed runs.
- `run`: the command to benchmark. It reads the puzzle input on stdin and prints
  the answer. The default is the executable `run` under `/bench/out`.
- Optional `submission.toml`: `prepare`, `run`, `language`, `category`
  (`"human"` by default, `"ai-assisted"` or `"ai"`: how the code was written,
  disclosed by the author; boards filter on it).
- Optional `downloads.toml`: `apt`, `oci`, `[[files]]` extras for the fetch
  manifest. Lockfile ecosystems (Cargo, npm, NuGet, PyPI) are detected.

### How the run command is executed

- `run = "bin/main"` executes the prepared executable directly. To pass simple,
  unquoted arguments directly, include a slash in the executable path, as in
  `run = "./main 4"` or `run = "bin/main --size=4"`.
- A command like `run = "python3 sol.py"`, or one with quotes, escapes, or shell
  operators, uses a `/bin/sh` launcher. The launcher changes into the prepared
  project directory before executing the command. Shell startup counts toward
  the measured time.
- Executable scripts still use their shebang interpreter when run directly.

In production the app listens on localhost only, behind oauth2-proxy with
the GitHub provider, which sets `X-Forwarded-User` to the GitHub login.
