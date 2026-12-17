"""Application settings, loaded from a TOML file named by AOC_LB_CONFIG."""

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    database_url: str = "sqlite:///data/leaderboard.db"
    data_dir: Path = Path("data")
    # Header set by the auth proxy (oauth2-proxy sends the GitHub login here).
    identity_header: str = "X-Forwarded-User"
    # Optional shared secret the proxy must send in X-Proxy-Secret.
    proxy_secret: str | None = None
    admin_users: tuple[str, ...] = ()
    max_queued_per_user: int = 10
    runs: int = 10
    warmup: int = 0
    # Development only: act as this user when the identity header is missing.
    dev_user: str | None = None
    # prog-bench checkout or installed worker; fetch_manifest.py is imported from <dir>/tools.
    prog_bench_dir: Path = Path("../prog-bench")
    # The worker's bench command (an installed worker's bin/bench, or a checkout's tools/flow).
    bench_command: str = "bench"
    # Trusted fixtures only: pass --local so prepare and runs execute on the host.
    bench_local: bool = False
    # Wall-clock limit for one whole bench invocation (fetch + prepare + all trials).
    job_timeout_seconds: int = 3600
    max_upload_mib: int = 50
    max_tree_mib: int = 200
    max_files: int = 5000
    extra: dict = field(default_factory=dict)


def load_settings(path: str | os.PathLike | None = None) -> Settings:
    path = path or os.environ.get("AOC_LB_CONFIG")
    if not path:
        return Settings()
    path = Path(path)
    with path.open("rb") as file:
        raw = tomllib.load(file)
    known = {name for name in Settings.__dataclass_fields__ if name != "extra"}
    values = {key: value for key, value in raw.items() if key in known}
    for key in ("data_dir", "prog_bench_dir"):
        if key in values:
            values[key] = (path.parent / Path(values[key]).expanduser()).resolve()
    if values.get("database_url", "").startswith("sqlite:///"):
        db = values["database_url"].removeprefix("sqlite:///")
        if not db.startswith(":") and not Path(db).is_absolute():
            values["database_url"] = f"sqlite:///{(path.parent / db).resolve()}"
    if "admin_users" in values:
        values["admin_users"] = tuple(values["admin_users"])
    return Settings(**values, extra={k: v for k, v in raw.items() if k not in known})
