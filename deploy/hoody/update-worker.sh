#!/usr/bin/env bash
# Bring the task worker to master's newest commit. Safe to run at any time and often: it
# does nothing when the worker is current, and the old worker finishes its tasks first
# (up to WORKER_FINISH_MINUTES) before the new one starts.
# Everything is in main(), because the checkout replaces this file while it runs.
set -euo pipefail

main() {
  cd "$(dirname "$0")/../.."
  exec 9>/tmp/agency-worker-update.lock
  flock -n 9 || { echo "an update is already running"; exit 0; }

  [[ -s deploy/hoody/worker.env ]] || { echo "deploy/hoody/worker.env is missing" >&2; exit 1; }

  git fetch --quiet origin master
  NEW="$(git rev-parse FETCH_HEAD)"
  LIVE="$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' agency-worker 2>/dev/null | sed -n 's/^GIT_COMMIT=//p' || true)"
  if [[ "$NEW" == "$LIVE" && "$(docker inspect -f '{{.State.Running}}' agency-worker)" == "true" ]]; then
    exit 0
  fi

  git checkout --quiet --detach "$NEW"
  export GIT_COMMIT="$NEW"
  compose=(docker compose -f deploy/hoody/worker.yml)
  "${compose[@]}" build --quiet
  "${compose[@]}" up -d
  docker image prune -f >/dev/null
  docker builder prune -f --keep-storage 3GB >/dev/null
  echo "worker now runs $NEW"
}

main "$@"
exit
