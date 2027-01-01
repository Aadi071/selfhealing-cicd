#!/usr/bin/env bash
# Shows and times a self-heal, the way users see it. Needs ./quickstart.sh first.
#
# Each run ships a new version, waits until it is green, sends it steady traffic
# through the ingress, then breaks it at runtime. The healer has to notice and
# roll back. MTTR here = first failed request -> last failed request.
#
#   ./scripts/measure-mttr.sh        # one run
#   ./scripts/measure-mttr.sh 5      # five runs + average
set -euo pipefail

RUNS="${1:-1}"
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
cooldown=$(healer get deploy healer -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="COOLDOWN")].value}')
results=()

for run in $(seq 1 "$RUNS"); do
  if [ "$run" -gt 1 ]; then
    echo "waiting ${cooldown:-60}s for the healer's cooldown"
    sleep $(( ${cooldown:-60} + 5 ))
  fi
  echo "=== run $run/$RUNS"
  k set env deploy/canary-app "VERSION=run-$(date +%s)" > /dev/null
  k rollout status deploy/canary-app --timeout=240s > /dev/null
  echo "new version is green"

  : > "$log"
  load & load_pid=$!
  sleep 10
  if grep -qv ' 200$' "$log" || [ ! -s "$log" ]; then
    echo "ERROR: the app was not healthy through $URL before the fault" >&2; exit 1
  fi

  before=$(events | wc -l)
  # Break every pod. Through the API server, because a port-forward reaches only one.
  for pod in $(k get pods -l app.kubernetes.io/name=app -o name); do
    kubectl get --raw "/api/v1/namespaces/canary/pods/${pod#pod/}:8080/proxy/fault/on" > /dev/null 2>&1 || true
  done
  echo "fault injected, waiting for the healer"

  event=""
  deadline=$(( $(date +%s) + 240 ))
  while [ "$(date +%s)" -lt "$deadline" ]; do
    if [ "$(events | wc -l)" -gt "$before" ]; then event=$(events | tail -1); break; fi
    sleep 2
  done
  stop_load
  echo "healer: ${event:-no answer within 240s}"
  case "$event" in *'"rollback_complete"'*) ;; *) exit 1 ;; esac
  if tail -5 "$log" | grep -qv ' 200$'; then echo "ERROR: requests are still failing" >&2; exit 1; fi

  mttr=$(awk '$2 != 200 { if (!first) first = $1; last = $1 } END { if (first) print last - first }' "$log")
  if [ -z "$mttr" ]; then echo "ERROR: no request failed, so there is nothing to time" >&2; exit 1; fi
  echo "users saw errors for ${mttr}s ($(grep -cv ' 200$' "$log") of $(wc -l < "$log") requests failed)"
  results+=("$mttr")
done

printf '%s\n' "${results[@]}" | awk '
  { sum += $1; if (NR == 1 || $1 < min) min = $1; if ($1 > max) max = $1 }
  END { printf "\nMTTR over %d run(s): avg %.1fs (min %ds, max %ds)\n", NR, sum / NR, min, max }'
