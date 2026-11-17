#!/usr/bin/env bash
# Pull-based deployment: run by trailplanner-deploy.timer every few minutes, as root.
#
#   1. fetch origin/main; nothing new -> exit
#   2. fast-forward only (a force-pushed or rewritten main is refused, not deployed)
#   3. install and run the tests as the unprivileged "trailplanner" user
#   4. restart the app and check /api/health/live
#   5. any failure -> back to the previous commit, reinstall, restart
#
# Git, pip and the tests never run as root. The server only needs a read-only deploy key
# for the repository; GitHub holds no credentials for the server.
set -Eeuo pipefail

APP_DIR="${TRAILPLANNER_DIR:-/opt/trailplanner}"
APP_USER="${TRAILPLANNER_USER:-trailplanner}"
SERVICE="${TRAILPLANNER_SERVICE:-trailplanner}"
BRANCH="${TRAILPLANNER_BRANCH:-main}"
HEALTH_URL="${TRAILPLANNER_HEALTH_URL:-http://127.0.0.1:8000/api/health/live}"
LOCK=/run/trailplanner-deploy.lock
FAILED=/var/lib/trailplanner-deploy/failed   # the last commit that failed: not retried until a newer one

log() { echo "trailplanner-deploy: $*"; }
as_app() { runuser -u "$APP_USER" -- "$@"; }
in_app() { as_app env -C "$APP_DIR" HOME="$APP_DIR" "$@"; }

exec 9>"$LOCK"
flock -n 9 || { log "another deploy is running"; exit 0; }

in_app git fetch --quiet origin "$BRANCH"
old=$(in_app git rev-parse HEAD)
new=$(in_app git rev-parse "origin/$BRANCH")
[[ "$old" == "$new" ]] && exit 0
if [[ -f "$FAILED" && "$(cat "$FAILED")" == "$new" ]]; then exit 0; fi

if ! in_app git merge-base --is-ancestor "$old" "$new"; then
  log "origin/$BRANCH is not a fast-forward of $old: refusing to deploy, fix it by hand"
  exit 1
fi
if [[ -n "$(in_app git status --porcelain --untracked-files=no)" ]]; then
  log "local changes in $APP_DIR: refusing to deploy over them"
  exit 1
fi

reinstall() { in_app .venv/bin/pip install --quiet -e ".[garmin,dev]"; }
healthy() {
  for _ in $(seq 1 20); do
    curl -fsS --max-time 3 "$HEALTH_URL" >/dev/null 2>&1 && return 0
    sleep 1
  done
  return 1
}
rollback() {
  log "deploy of ${new:0:7} failed: going back to ${old:0:7} (it is not retried; push a fix)"
  mkdir -p "$(dirname "$FAILED")" && echo "$new" > "$FAILED"
  in_app git reset --quiet --hard "$old"   # safe: the tree was clean before the deploy
  reinstall || true
  systemctl restart "$SERVICE" || true
  healthy && log "back on ${old:0:7}" || log "WARNING: the app is not healthy after the rollback either"
  exit 1
}

log "deploying ${old:0:7} -> ${new:0:7}"
in_app git merge --quiet --ff-only "$new" || rollback
reinstall || rollback
in_app .venv/bin/python -m pytest -q -p no:cacheprovider >/dev/null || { log "tests failed"; rollback; }
systemctl restart "$SERVICE" || rollback
healthy || { log "health check failed"; rollback; }
log "now running ${new:0:7}"
