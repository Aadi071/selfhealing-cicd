#!/usr/bin/env bash
# One-command bootstrap: stands up the ENTIRE self-healing platform on a local
# kind cluster - monitoring, the canary app, and the self-healing controller
# running in-cluster. Requires only Docker, kind, and kubectl.
#
#   git clone <repo> && cd selfhealing-cicd && ./quickstart.sh
#
# Re-runnable: skips the cluster if it already exists.
set -euo pipefail
CLUSTER="${CLUSTER:-selfheal}"
ROOT="$(cd "$(dirname "$0")" && pwd)"
say() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }

say "checking prerequisites"
for c in docker kind kubectl; do
  command -v "$c" >/dev/null 2>&1 || { echo "ERROR: '$c' is not installed. See README."; exit 1; }
done
docker info >/dev/null 2>&1 || { echo "ERROR: Docker is not running. Start Docker and retry."; exit 1; }

if kind get clusters 2>/dev/null | grep -qx "$CLUSTER"; then
  say "kind cluster '$CLUSTER' already exists - reusing it"
else
  say "creating kind cluster '$CLUSTER'"
  kind create cluster --name "$CLUSTER" --config "$ROOT/kind-config.yaml"
fi

say "installing ingress-nginx"
kubectl apply -f https://kind.sigs.k8s.io/examples/ingress/deploy-ingress-nginx.yaml
kubectl -n ingress-nginx wait --for=condition=ready pod \
  --selector=app.kubernetes.io/component=controller --timeout=180s || true

say "building images (canary + healer)"
docker build -t canary:dev --build-arg VERSION=dev "$ROOT/canary"
docker build -t healer:dev "$ROOT/controller"
kind load docker-image canary:dev healer:dev --name "$CLUSTER"

say "deploying observability (Prometheus + Grafana)"
kubectl apply -k "$ROOT/k8s/observability"

say "deploying the canary app"
kubectl create namespace canary --dry-run=client -o yaml | kubectl apply -f -
kubectl kustomize "$ROOT/k8s/apps/canary" \
  | sed 's#ghcr.io/aadi071/canary:dev#canary:dev#' | kubectl apply -f -

say "deploying the self-healing controller (in-cluster)"
# Earlier versions ran it in the canary namespace. Two healers would both roll back.
kubectl -n canary delete deploy/healer rolebinding/healer role/healer serviceaccount/healer --ignore-not-found
kubectl kustomize "$ROOT/k8s/controller" \
  | sed 's#ghcr.io/aadi071/healer:dev#healer:dev#' | kubectl apply -f -

say "waiting for everything to be ready"
kubectl -n canary     rollout status deploy/canary-app --timeout=240s
kubectl -n selfhealing rollout status deploy/healer    --timeout=150s
kubectl -n monitoring rollout status deploy/prometheus --timeout=180s
kubectl -n monitoring rollout status deploy/grafana    --timeout=180s

cat <<'EOF'

============================================================
  Self-healing platform is UP.
============================================================

Watch the controller:
  kubectl -n selfhealing logs deploy/healer -f

Open Grafana (anonymous view):
  kubectl -n monitoring port-forward svc/grafana 3000:3000
  # browse http://localhost:3000 -> "Canary Health & Deploys"

See it heal a green deploy that goes bad:
  ./scripts/measure-mttr.sh
  # ships a new version, sends it traffic, breaks it, and times the rollback.

Tear it all down:
  ./teardown.sh
EOF
