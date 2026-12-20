#!/usr/bin/env bash
# End-to-end demo on a local kind cluster. Safe to re-run.
#   ./scripts/demo.sh                  # everything
#   SKIP_CLUSTER=1 ./scripts/demo.sh   # reuse an existing cluster
# Requires: docker, kind, kubectl, curl.
set -euo pipefail

CLUSTER="${CLUSTER:-shipdata}"
NS="${NS:-shipdata-dev}"
TAG="${TAG:-0.1.0}"
HOST="data-api.localtest.me"
API_KEY="changeme"   # the placeholder from k8s/base/secret.yaml

step() { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
need() { command -v "$1" >/dev/null || { echo "missing tool: $1"; exit 1; }; }
for t in docker kind kubectl curl; do need "$t"; done

if [[ -z "${SKIP_CLUSTER:-}" ]]; then
  if kind get clusters | grep -qx "$CLUSTER"; then
    step "kind cluster '$CLUSTER' already exists"
  else
    step "Creating kind cluster '$CLUSTER'"
    kind create cluster --name "$CLUSTER" --config k8s/kind-config.yaml
  fi
fi
if ! kubectl get namespace ingress-nginx >/dev/null 2>&1; then
  step "Installing ingress-nginx + metrics-server"
  make ingress
fi

step "Building images (multi-stage, non-root)"
docker build -q -f docker/etl.Dockerfile -t "shipdata-etl:${TAG}" .
docker build -q -f docker/api.Dockerfile -t "shipdata-api:${TAG}" .
docker image ls --format '{{.Repository}}:{{.Tag}}  {{.Size}}' | grep shipdata

step "Loading images into kind nodes (no registry needed)"
kind load docker-image "shipdata-etl:${TAG}" "shipdata-api:${TAG}" --name "$CLUSTER"

step "Applying dev overlay (kubectl apply -k)"
kubectl apply -k k8s/overlays/dev

step "Waiting for the seed Job to generate raw data"
kubectl -n "$NS" wait --for=condition=complete job/seed-sample-data --timeout=180s

step "API pods are Running but NOT Ready yet: no warehouse exists (readiness = /readyz)"
kubectl -n "$NS" get pods -l app.kubernetes.io/name=data-api

step "Triggering the nightly CronJob now (kubectl create job --from=cronjob)"
JOB="etl-manual-$(date +%s)"
kubectl -n "$NS" create job "$JOB" --from=cronjob/shipments-etl
kubectl -n "$NS" wait --for=condition=complete "job/$JOB" --timeout=300s
kubectl -n "$NS" logs "job/$JOB" | tail -n 3

step "Waiting for the API to become Ready"
kubectl -n "$NS" rollout status deploy/data-api --timeout=180s
kubectl -n "$NS" wait --for=condition=ready pod -l app.kubernetes.io/name=data-api --timeout=120s

step "Calling the API through the Ingress (http://${HOST})"
curl -fsS "http://${HOST}/healthz"; echo
curl -fsS -H "X-API-Key: ${API_KEY}" "http://${HOST}/v1/hubs"; echo
curl -fsS -H "X-API-Key: ${API_KEY}" "http://${HOST}/v1/runs/latest"; echo
echo "Unauthenticated request (expect 401):"
curl -s -o /dev/null -w '%{http_code}\n' "http://${HOST}/v1/hubs"

step "What is running"
kubectl -n "$NS" get deploy,po,svc,ingress,hpa,pdb,cronjob,job,pvc

cat <<MSG

Done. Try next:
  kubectl -n $NS describe pod -l app.kubernetes.io/name=data-api   # probes, events
  kubectl -n $NS create -f k8s/jobs/etl-backfill-job.yaml           # Indexed Job backfill
  kubectl -n $NS top pods                                           # needs metrics-server
  make kind-down                                                    # delete the cluster
MSG
