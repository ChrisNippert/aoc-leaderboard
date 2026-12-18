#!/usr/bin/env bash
# Deploy the committed tree (HEAD) to the cloud host and restart the services.
#
#   deploy/cloud/push.sh <ssh-target>        e.g. deploy/cloud/push.sh ubuntu@cloud-host
#
# The host needs the one-time setup in docs/deploy.md (aoc user, /srv/aoc-leaderboard with
# config.toml and data/, uv, the systemd units). config.toml, data/ and the venv are left alone.
set -euo pipefail
target=${1:?usage: deploy/cloud/push.sh <ssh-target>}
cd "$(git rev-parse --show-toplevel)"
if [[ -n $(git status --porcelain --untracked-files=no) ]]; then
    echo "note: uncommitted changes are not deployed; deploying $(git rev-parse --short HEAD)" >&2
fi
revision=$(git rev-parse --short HEAD)
remote=$(cat <<'REMOTE'
set -euo pipefail
staging=$(mktemp -d)
trap 'rm -rf "$staging"' EXIT
tar -x -C "$staging"
# Replace the code; keep config.toml, data/, the venv and uv's Python and cache.
sudo find /srv/aoc-leaderboard -mindepth 1 -maxdepth 1 ! -name config.toml ! -name data ! -name .venv \
    ! -name .local ! -name .cache -exec rm -rf {} +
sudo cp -a "$staging"/. /srv/aoc-leaderboard/
sudo chown -R aoc:aoc /srv/aoc-leaderboard
echo "$REVISION" | sudo -u aoc tee /srv/aoc-leaderboard/REVISION >/dev/null
sudo -u aoc -H sh -c 'cd /srv/aoc-leaderboard && /usr/local/bin/uv sync --frozen --no-dev --quiet'
sudo cp /srv/aoc-leaderboard/deploy/cloud/aoc-web.service /srv/aoc-leaderboard/deploy/cloud/aoc-worker-api.service \
    /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl restart aoc-web aoc-worker-api
sudo systemctl enable --quiet aoc-web aoc-worker-api
systemctl is-active aoc-web aoc-worker-api
curl -fsS --retry 15 --retry-connrefused --retry-delay 1 http://127.0.0.1:8000/healthz && echo " deployed $REVISION"
REMOTE
)
# The archive goes over stdin; the remote script is passed as the command.
git archive --format=tar HEAD | ssh "$target" "REVISION=$revision bash -c $(printf '%q' "$remote")"
