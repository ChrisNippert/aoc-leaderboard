"""Settings. The cloud side (web app + worker API) reads AOC_LB_CONFIG; the home runner reads AOC_RUNNER_CONFIG."""

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


def _read(path) -> tuple[Path, dict]:
    path = Path(path)
    with path.open("rb") as file:
        return path, tomllib.load(file)


def _resolve(base: Path, value) -> Path:
    return (base.parent / Path(value).expanduser()).resolve()


@dataclass(frozen=True)
class Settings:
    database_url: str = "sqlite:///data/leaderboard.db"
    data_dir: Path = Path("data")
    # "keys": invite-only access keys issued by an admin (no proxy needed).
    # "proxy": trust identity_header from an auth proxy such as oauth2-proxy.
    auth_mode: str = "keys"
    # Signs anonymous pseudonyms. Set a long random value and keep it stable.
    secret_key: str = "change-me"
    # Key-mode session cookie lifetime, and whether it needs HTTPS.
    session_days: int = 30
    cookie_secure: bool = True
    # Header set by the auth proxy (oauth2-proxy sends the GitHub login here).
    identity_header: str = "X-Forwarded-User"
    # Optional shared secret the proxy must send in X-Proxy-Secret.
    proxy_secret: str | None = None
    admin_users: tuple[str, ...] = ()
    max_queued_per_user: int = 10
    # Benchmark parameters sent to workers with every job.
    runs: int = 10
    warmup: int = 2
    # Development only: act as this user when the identity header is missing.
    dev_user: str | None = None
    max_upload_mib: int = 50
    max_tree_mib: int = 200
    max_files: int = 5000
    # Worker API: {worker name: bearer token}. Leases expire without heartbeats.
    worker_tokens: dict = field(default_factory=dict)
    lease_seconds: int = 180
    # A worker counts as online if it called the API this recently.
    worker_online_seconds: int = 120
    extra: dict = field(default_factory=dict)


def load_settings(path: str | os.PathLike | None = None) -> Settings:
    path = path or os.environ.get("AOC_LB_CONFIG")
    if not path:
        return Settings()
    path, raw = _read(path)
    known = {name for name in Settings.__dataclass_fields__ if name != "extra"}
    values = {key: value for key, value in raw.items() if key in known}
    if "data_dir" in values:
        values["data_dir"] = _resolve(path, values["data_dir"])
    if values.get("database_url", "").startswith("sqlite:///"):
        db = values["database_url"].removeprefix("sqlite:///")
        if not db.startswith(":") and not Path(db).is_absolute():
            values["database_url"] = f"sqlite:///{_resolve(path, db)}"
    if "admin_users" in values:
        values["admin_users"] = tuple(values["admin_users"])
    return Settings(**values, extra={k: v for k, v in raw.items() if k not in known})


@dataclass(frozen=True)
class RunnerSettings:
    # Worker API base URL, usually the local end of the SSH tunnel.
    api_url: str = "http://127.0.0.1:9001"
    worker: str = "home"
    token: str = ""
    # The installed prog-bench worker's bench command.
    bench_command: str = "bench"
    # Trusted fixtures only: pass --local so prepare and runs execute on the host.
    bench_local: bool = False
    # Job work dirs and the download cache (keep them on the big disk).
    work_dir: Path = Path("runner-data/work")
    cache_dir: Path = Path("runner-data/cache")
    # Wall-clock limit for one whole bench invocation (fetch + prepare + all trials).
    job_timeout_seconds: int = 3600
    poll_seconds: float = 2.0


def load_runner_settings(path: str | os.PathLike | None = None) -> RunnerSettings:
    path = path or os.environ.get("AOC_RUNNER_CONFIG")
    if not path:
        return RunnerSettings()
    path, raw = _read(path)
    values = {key: value for key, value in raw.items() if key in RunnerSettings.__dataclass_fields__}
    for key in ("work_dir", "cache_dir"):
        if key in values:
            values[key] = _resolve(path, values[key])
    return RunnerSettings(**values)
