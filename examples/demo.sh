#!/usr/bin/env bash
# Shows one full cycle: Pending pods -> new nodes -> less load -> nodes removed.
# Needs the pca-demo cluster and KUBECONFIG from the quick start in README.md.
set -euo pipefail
cd "$(dirname "$0")/.."

: "${KUBECONFIG:?set KUBECONFIG to the pca-demo kubeconfig, see README.md}"
if [ "$(kubectl config current-context)" != "k3d-pca-demo" ]; then
  echo "KUBECONFIG does not point to the pca-demo cluster" >&2
  exit 1
fi

mkdir -p .tmp
log=.tmp/demo.log
: > "$log"
autoscaler=""
stop() {
  if [ -n "$autoscaler" ]; then kill "$autoscaler" 2>/dev/null || true; fi
}
trap stop EXIT

say() { printf '\n\033[1;36m# %s\033[0m\n' "$*"; }
run() { printf '\033[1;32m$\033[0m %s\n' "$*"; "$@"; }

shown=0
state=""
# Print new log lines and the cluster state, but only when something has changed.
report() {
  local total nodes ready want now
  total=$(wc -l < "$log")
  if [ "$total" -gt "$shown" ]; then
    sed -n "$((shown + 1)),${total}p" "$log" | grep -E 'Pending pods|Created|Removing|Evicted|Removed' | cut -d' ' -f2,4- || true
    shown=$total
  fi
  nodes=$(kubectl get nodes --no-headers | grep -c ' Ready' || true)
  ready=$(kubectl get deployment load -o jsonpath='{.status.readyReplicas}')
  want=$(kubectl get deployment load -o jsonpath='{.spec.replicas}')
  now="nodes: $nodes   pods: ${ready:-0}/$want"
  if [ "$now" != "$state" ]; then
    printf '\033[1;33m%s\033[0m\n' "$now"
    state=$now
  fi
}
# wait_for NODES PODS: up to three minutes
wait_for() {
  for _ in $(seq 1 180); do
    report
    if [ "$state" = "nodes: $1   pods: $2/$2" ]; then return; fi
    sleep 1
  done
  echo "Timed out waiting for $1 node(s) and $2 pod(s), see $log" >&2
  exit 1
}

say "One server node, room for a few pods. Ask for 12"
run kubectl create deployment load --image=registry.k8s.io/pause:3.10 --replicas=12
sleep 3
run kubectl get deployment load

say "Start the autoscaler"
uv run py-cluster-autoscaler --config examples/config.yaml --kubeconfig "$KUBECONFIG" 2> "$log" &
autoscaler=$!
wait_for 3 12

say "The load is gone: idle nodes are drained and removed"
run kubectl scale deployment load --replicas=1
wait_for 1 1

run kubectl get nodes
kubectl delete deployment load > /dev/null
