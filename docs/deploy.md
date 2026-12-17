# Deployment

Two machines:

- **Cloud host** (weak hardware, public): nginx, oauth2-proxy, the web app, the worker API,
  SQLite and stored files. It needs no KVM and no prog-bench install.
- **Home server** (consistent hardware, behind NAT): the prog-bench worker and the runner. It
  opens an SSH tunnel to the cloud and pulls jobs. The cloud never connects to it.

```
browser ──https──► nginx :443 ──► oauth2-proxy :4180 ──► web app 127.0.0.1:8000 ─┐
                                                                                  ├─ SQLite + data/
home runner ──► 127.0.0.1:9001 ══ssh -L══► worker API 127.0.0.1:9001 (cloud) ─────┘
```

## Access control

The default is **key mode** (`auth_mode = "keys"`): invite-only, with no accounts anyone can
create. Create the first admin on the cloud host:

```sh
sudo -u aoc env AOC_LB_CONFIG=/srv/aoc-leaderboard/config.toml \
    /srv/aoc-leaderboard/.venv/bin/python -m aoc_leaderboard.cli create-user <name> --admin
```

It prints a one-time access key. Sign in at `/login`, then invite others from the admin page.
Each invite shows a key once. "New key" revokes the old one and signs that person out, and
"disable" locks them out. In key mode, skip oauth2-proxy and point nginx straight at the app.

**Proxy mode** (`auth_mode = "proxy"`) uses GitHub sign-in through oauth2-proxy instead, with
`github_users` as the invite list. Steps 3–4 below set that up.

## Cloud host

1. Create a service user and check out the repo:
   ```sh
   sudo useradd --system --create-home --home-dir /srv/aoc-leaderboard aoc
   sudo -u aoc git clone <repo-url> /srv/aoc-leaderboard
   cd /srv/aoc-leaderboard && sudo -u aoc uv sync --no-dev
   sudo -u aoc cp deploy/cloud/config.toml.example config.toml   # set admin_users and the worker token
   sudo -u aoc mkdir -p data
   ```
2. Install the units and start them:
   ```sh
   sudo cp deploy/cloud/aoc-web.service deploy/cloud/aoc-worker-api.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now aoc-web aoc-worker-api
   ```
3. oauth2-proxy: create a GitHub OAuth app (callback `https://<domain>/oauth2/callback`), fill in
   `deploy/cloud/oauth2-proxy.cfg` and install it as `/etc/oauth2-proxy/aoc.cfg`. Run it with your
   distribution's unit, or `oauth2-proxy --config /etc/oauth2-proxy/aoc.cfg` under systemd.
4. nginx: copy `deploy/cloud/nginx.conf` to `sites-available`, set `server_name` and the cert
   paths, enable it, then `sudo nginx -t && sudo systemctl reload nginx`. Get certificates with
   `certbot --nginx`.
5. Firewall: open only 22, 80 and 443. Ports 4180, 8000 and 9001 listen on localhost only.

To **invite someone** in proxy mode, add their GitHub login to `github_users` in the oauth2-proxy
config and restart oauth2-proxy. In key mode, use the admin page. To make someone an admin, add them to `admin_users` and restart `aoc-web`.

**Backups**: copy `data/` regularly. It holds the database, private inputs and source blobs. For
a consistent database copy, use `sqlite3 data/leaderboard.db ".backup /path/backup.db"`.

## Home server

1. SSH: give the home user a key that can log in to the cloud, and add a host alias in
   `~/.ssh/config`:
   ```
   Host aoc-cloud
       HostName <cloud-host>
       User <cloud-user>
       IdentityFile ~/.ssh/aoc_cloud
   ```
   The cloud account only needs to allow port forwarding. Optionally restrict that key in the
   cloud's `authorized_keys` with
   `restrict,port-forwarding,permitopen="127.0.0.1:9001",command="/bin/false"`.
2. Install the prog-bench worker (see the prog-bench README), for example to
   `/mnt/data/bench-worker`.
3. Check out this repo, `uv sync --no-dev`, then copy `deploy/home/runner.toml.example` to
   `runner.toml` and set the token.
4. Install and start the user units, and keep them running without a login session:
   ```sh
   mkdir -p ~/.config/systemd/user
   cp deploy/home/aoc-tunnel.service deploy/home/aoc-runner.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now aoc-tunnel aoc-runner
   sudo loginctl enable-linger "$USER"
   ```
5. Check: `journalctl --user -u aoc-runner -f`. The admin page shows the worker as online.

## Worker image and apt cache

- **Toolchains in the image**: `deploy/home/bench-image.toml` lists the packages baked into the
  guest (compilers, interpreters). Install a worker with it:
  ```sh
  ../prog-bench/tools/install-bench /mnt/data/bench-worker-N --config deploy/home/bench-image.toml
  ```
  Submissions' `apt` lists only download what the image lacks. The installed package versions are
  recorded in `vm/packages.txt` inside the worker directory. Keep the image fixed during a
  competition.
- **apt cache**: `deploy/home/apt-cacher-ng/` has a Containerfile and a Podman quadlet. Set the
  proxy in the installed worker's `bench.toml`:
  ```toml
  [fetch]
  apt_proxy = "http://100.81.17.105:3142"
  ```
  Use an address the fetch guest can reach through passt (a LAN or Tailscale address of the
  worker, not 127.0.0.1). Repeated apt downloads then come from the local cache.

## Live progress

`bench` prints `bench-progress:` lines (fetch, prepare, verification, measured N/M, baseline N/M).
The runner forwards the latest step with its heartbeats, and the submission and admin pages show
it.

## Failure behavior

- **Tunnel or cloud down**: the runner backs off up to 5 minutes and retries. Jobs wait in the
  queue.
- **Runner dies mid-job**: the job's lease expires (`lease_seconds`, default 180 s) and it goes
  back in the queue. After 3 attempts it is marked failed.
- **Benchmark consistency**: every result records the worker's image digest and host details.
  Keep the home server's prog-bench install fixed during the competition. If you rebuild it,
  rerun the board from the admin page.
