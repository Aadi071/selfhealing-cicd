#!/usr/bin/env bash
# Ships a version that is broken from the start and counts how many requests fail
# before the healer removes it. Needs ./quickstart.sh first.
#
# A new version gets its pods one at a time (minReadySeconds in k8s/base), so the
# healer should stop it while most users are still on the old version.
#
#   ./scripts/test-canary.sh
set -euo pipefail

URL="${URL:-http://127.0.0.1:80}"
HOST="${HOST_HEADER:-canary.127.0.0.1.nip.io}"
k() { kubectl -n canary "$@"; }
healer() { kubectl -n selfhealing "$@"; }
# The healer watches other apps too, so read only the events of this one.
events() { healer logs deploy/healer --tail=-1 | grep '"namespace": "canary", "deployment": "canary-app"' || true; }

log=$(mktemp)
load_pid=""
stop_load() {
  if [ -n "$load_pid" ]; then kill "$load_pid" 2>/dev/null || true; wait "$load_pid" 2>/dev/null || true; fi
  load_pid=""
}
trap 'stop_load; rm -f "$log"' EXIT

load() {
  while :; do
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -H "Host: $HOST" "$URL/work" || true)
    echo "$(date +%s) $code" >> "$log"
    sleep 0.1
  done
}

healer rollout status deploy/healer --timeout=60s > /dev/null
k rollout status deploy/canary-app --timeout=240s > /dev/null
load & load_pid=$!
sleep 5
if grep -qv ' 200$' "$log" || [ ! -s "$log" ]; then
  echo "ERROR: the app is not healthy through $URL" >&2; exit 1
fi

: > "$log"
before=$(events | wc -l)
k set env deploy/canary-app "VERSION=broken-$(date +%s)" FAULT_MODE=true > /dev/null
echo "broken version shipped, waiting for the healer"

event=""
deadline=$(( $(date +%s) + 240 ))
while [ "$(date +%s)" -lt "$deadline" ]; do
  if [ "$(events | wc -l)" -gt "$before" ]; then event=$(events | tail -1); break; fi
  sleep 2
done
stop_load
echo "healer: ${event:-no answer within 240s}"
case "$event" in *'"rollback_complete"'*) ;; *)
  echo "ERROR: the broken version may still be live. Go back with: kubectl -n canary rollout undo deploy/canary-app" >&2
  exit 1 ;;
esac
if tail -5 "$log" | grep -qv ' 200$'; then echo "ERROR: requests are still failing" >&2; exit 1; fi

awk '$2 != 200 { if (!first) first = $1; last = $1; failed++ }
     first { seen++; if ($2 != 200) upto = seen }
  END {
    if (!failed) { print "ERROR: no request failed, so the broken version never got traffic"; exit 1 }
    printf "%d of %d requests failed (%.0f%%) in the %ds the broken version was live\n", failed, upto, 100 * failed / upto, last - first
  }' "$log"
