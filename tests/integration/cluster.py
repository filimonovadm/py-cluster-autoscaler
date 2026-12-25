"""A throwaway k3d cluster and helpers for integration tests."""

import hashlib
import json
import os
import secrets
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any

REPO = Path(__file__).parents[2]
USER_KUBECONFIG = Path.home() / '.kube' / 'config'
MANAGED_LABEL = 'py-cluster-autoscaler/managed=true'


def step(message: str) -> None:
    print(f'{time.strftime("%H:%M:%S")} == {message}', flush=True)


def wait_until[T](what: str, check: Callable[[], T], timeout: float = 90) -> T:
    """Poll until check() returns a true value, and return it."""
    deadline = time.monotonic() + timeout
    while not (value := check()):
        assert time.monotonic() < deadline, (
            f'timed out after {timeout}s: {what}'
        )
        time.sleep(0.5)
    return value


class Cluster:
    def __init__(self, name: str) -> None:
        self.name = name
        self.server = f'k3d-{name}-server-0'
        self.workdir = REPO / '.tmp' / name
        self.workdir.mkdir(parents=True)
        self.kubeconfig = self.workdir / 'kubeconfig'
        # k3d edits the default kubeconfig when it deletes a cluster, so
        # replace the default.
        self.env = os.environ | {'KUBECONFIG': str(self.kubeconfig)}

    def run(
            self,
            *command: str,
            stdin: str | None = None,
            check: bool = True,
    ) -> str:
        result = subprocess.run(
            command,
            input=stdin,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        if check:
            assert result.returncode == 0, (
                f'{" ".join(command)}: {result.stderr}'
            )
        return result.stdout

    def kubectl(
            self,
            *args: str,
            stdin: str | None = None,
            check: bool = True,
    ) -> str:
        return self.run(
            'kubectl',
            '--kubeconfig',
            str(self.kubeconfig),
            *args,
            stdin=stdin,
            check=check,
        )

    def get(self, *args: str) -> dict[str, Any]:
        result: dict[str, Any] = json.loads(
            self.kubectl('get', *args, '-o', 'json'))
        return result

    def containers(self) -> dict[str, tuple[str, str]]:
        """Return node containers of this cluster:

        name -> (id, start time).
        """
        names = [
            node['name']
            for node in json.loads(
                self.run('k3d', 'node', 'list', '-o', 'json'))
            if node['runtimeLabels']['k3d.cluster'] == self.name
            and 'role' in node
        ]
        details = json.loads(self.run('docker', 'inspect', *names))
        return {
            d['Name'].lstrip('/'): (d['Id'], d['State']['StartedAt'])
            for d in details
        }

    def managed_nodes(self) -> set[str]:
        return {
            n['metadata']['name']
            for n in self.get('nodes', '-l', MANAGED_LABEL)['items']
        }

    def pods_on(self, node: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = self.get(
            'pods', '-A', '--field-selector', f'spec.nodeName={node}')['items']
        return [
            pod
            for pod in items
            if pod['status']['phase'] not in ('Succeeded', 'Failed')
        ]

    def free_server_slots(self) -> int:
        allocatable = self.get('node', self.server)['status']['allocatable'][
            'pods'
        ]
        return int(allocatable) - len(self.pods_on(self.server))

    def deploy_load(self, replicas: int) -> None:
        """Create tiny pods that stop quickly.

        Terminating pods keep their slots.
        """
        container = {
            'name': 'pause',
            'image': 'registry.k8s.io/pause:3.10',
            'resources': {'requests': {'cpu': '10m', 'memory': '16Mi'}},
        }
        deployment = {
            'apiVersion': 'apps/v1',
            'kind': 'Deployment',
            'metadata': {'name': 'load', 'namespace': 'default'},
            'spec': {
                'replicas': replicas,
                'selector': {'matchLabels': {'app': 'load'}},
                'template': {
                    'metadata': {'labels': {'app': 'load'}},
                    'spec': {
                        'terminationGracePeriodSeconds': 1,
                        'containers': [container],
                    },
                },
            },
        }
        self.kubectl('apply', '-f', '-', stdin=json.dumps(deployment))

    def scale_load(self, replicas: int) -> None:
        self.kubectl('scale', 'deployment/load', f'--replicas={replicas}')
        wait_until(
            f'{replicas} load pods', lambda: self.load_is_ready(replicas))

    def load_is_ready(self, replicas: int) -> bool:
        pods = self.get('pods', '-l', 'app=load')['items']
        ready = self.get('deployment', 'load')['status'].get(
            'readyReplicas', 0)
        return bool(len(pods) == ready == replicas)


@contextmanager
def k3d_cluster(max_pods: int, *create_args: str) -> Iterator[Cluster]:
    """Create one server without agents.

    Delete only this cluster, also after a failure.
    """
    docker = subprocess.run(['docker', 'info'], capture_output=True, text=True)
    assert docker.returncode == 0, f'Docker is not available: {docker.stderr}'
    user_kubeconfig = _hash(USER_KUBECONFIG)
    cluster = Cluster(f'pca-it-{secrets.token_hex(3)}')
    step(f'creating cluster {cluster.name}')
    try:
        cluster.run(
            'k3d',
            'cluster',
            'create',
            cluster.name,
            '--servers',
            '1',
            '--agents',
            '0',
            '--no-lb',
            '--timeout',
            '120s',
            '--kubeconfig-update-default=false',
            '--kubeconfig-switch-context=false',
            '--k3s-arg',
            '--disable=traefik,servicelb,metrics-server@server:*',
            '--k3s-arg',
            f'--kubelet-arg=max-pods={max_pods}@server:*',
            *create_args,
        )
        cluster.kubeconfig.touch(mode=0o600)
        cluster.kubeconfig.write_text(
            cluster.run('k3d', 'kubeconfig', 'get', cluster.name))
        for name in ('coredns', 'local-path-provisioner'):
            rollout = (
                'rollout',
                'status',
                f'deployment/{name}',
                '--timeout=90s',
            )
            wait_until(f'{name} exists', partial(_exists, cluster, name))
            cluster.kubectl('-n', 'kube-system', *rollout)
        yield cluster
    finally:
        step(f'deleting cluster {cluster.name}')
        cluster.run('k3d', 'cluster', 'delete', cluster.name)
        shutil.rmtree(cluster.workdir)
        assert _hash(USER_KUBECONFIG) == user_kubeconfig, (
            '~/.kube/config was changed'
        )
        left = cluster.run(
            'docker', 'ps', '-a', '--format', '{{.Names}}').splitlines()
        assert not [
            name
            for name in left
            if cluster.name in name
        ]


def _exists(cluster: Cluster, deployment: str) -> bool:
    args = ('-n', 'kube-system', 'get', 'deployment', deployment, '-o', 'name')
    return bool(cluster.kubectl(*args, check=False))


def _hash(path: Path) -> str | None:
    return (
        hashlib.sha256(path.read_bytes()).hexdigest()
        if path.exists()
        else None
    )
