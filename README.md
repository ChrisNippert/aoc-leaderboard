# aoc-leaderboard

Submission portal, job queue, results store and speedrun-style leaderboard for
the 2026 Advent of Code optimization competition. Benchmarks run on
[prog-bench](../prog-bench) workers. See [docs/design.md](docs/design.md).

## Development

```sh
cp config.example.toml config.toml   # set admin_users, dev_user and bench_command
export AOC_LB_CONFIG=config.toml

# Web app (use 127.0.0.1 behind the proxy in production)
uv run uvicorn --factory aoc_leaderboard.web.app:create_app --host 100.81.17.105 --port 8000

# Runner, on a KVM worker with an installed prog-bench worker
uv run python -m aoc_leaderboard.runner          # loop forever
uv run python -m aoc_leaderboard.runner --once   # one job

uv run pytest
```

The schema is created with `create_all` (no migrations yet). After a model
change in development, move `data/leaderboard.db` aside and restart.

## Submission layout

A project folder or archive with:

- `prepare.sh`: build script. prog-bench runs it as root in an offline VM
  with `/bench/src`, `/bench/deps` and `/bench/out` as arguments. Packages it
  installs persist into the timed runs.
- `run`: executable under `/bench/out` that reads stdin and prints the answer.
- Optional `submission.toml`: `prepare`, `run`, `language`.
- Optional `downloads.toml`: `apt`, `oci`, `[[files]]` extras for the fetch
  manifest. Lockfile ecosystems (Cargo, npm, NuGet, PyPI) are detected.

In production the app listens on localhost only, behind oauth2-proxy with
the GitHub provider, which sets `X-Forwarded-User` to the GitHub login.
