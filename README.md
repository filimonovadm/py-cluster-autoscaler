# py-cluster-autoscaler

[![CI](https://github.com/filimonovadm/py-cluster-autoscaler/actions/workflows/ci.yml/badge.svg)](https://github.com/filimonovadm/py-cluster-autoscaler/actions/workflows/ci.yml)

**Adds Kubernetes nodes when your pods have no space. Removes nodes when they are almost empty.**

Your app can grow, and you do not pay for servers that do nothing.

![Demo: 12 pods wait, two nodes are added, then removed when the load is gone](docs/demo.gif)

## Why it is safe

- It follows PodDisruptionBudgets when it moves pods.
- If something goes wrong before a node is deleted, the node goes back to work.
- It removes only the nodes it manages.
- You set the minimum and maximum number of nodes.
- Dry-run mode shows the plan and changes nothing.

## Tech

Python, Kubernetes API, Helm, Argo CD, GitHub Actions, Trivy, Prometheus metrics. 200 unit tests, plus tests on real k3d clusters.

## Try it

You need Docker, [uv](https://docs.astral.sh/uv/), k3d and kubectl. It runs on your computer. You do not need a cloud account.

```bash
make setup
mkdir -p .tmp
export KUBECONFIG="$PWD/.tmp/pca-demo.kubeconfig"

k3d cluster create pca-demo --servers 1 --agents 0 --no-lb \
  --kubeconfig-update-default=false --kubeconfig-switch-context=false \
  --k3s-arg '--disable=traefik,servicelb,metrics-server@server:*' \
  --k3s-arg '--kubelet-arg=max-pods=8@server:*'
k3d kubeconfig get pca-demo > "$KUBECONFIG"
kubectl -n kube-system wait --for=create deployment/coredns --timeout=60s
kubectl -n kube-system rollout status deployment/coredns

./examples/demo.sh

k3d cluster delete pca-demo
```

## Limits

It works with [k3d](https://k3d.io) nodes only. There is no cloud provider yet.

More details (in Russian): [README.ru.md](README.ru.md)

## License

[MIT](LICENSE)
