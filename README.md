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

- `prepare.sh`: build script. prog-bench runs it as root in an offline VM
  with `/bench/src`, `/bench/deps` and `/bench/out` as arguments. Packages it
  installs persist into the timed runs.
- `run`: executable under `/bench/out` that reads stdin and prints the answer.
- Optional `submission.toml`: `prepare`, `run`, `language`, `category`
  (`"human"` by default, `"ai-assisted"` or `"ai"`: how the code was written,
  disclosed by the author; boards filter on it).
- Optional `downloads.toml`: `apt`, `oci`, `[[files]]` extras for the fetch
  manifest. Lockfile ecosystems (Cargo, npm, NuGet, PyPI) are detected.

In production the app listens on localhost only, behind oauth2-proxy with
the GitHub provider, which sets `X-Forwarded-User` to the GitHub login.
