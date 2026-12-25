"""Integration A:

the autoscaler runs as a host process against a real k3d cluster.
"""

import json
import re
import socket
import subprocess
import sys
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from math import ceil
from pathlib import Path
from typing import Any

import yaml
from integration.cluster import Cluster, k3d_cluster, step, wait_until

SERVER_PODS = 6
NODE_PODS = 5


class Process:
    def __init__(self, port: int, log: Path) -> None:
        self._port = port
        self._log = log

    @property
    def log(self) -> str:
        return self._log.read_text()

    def metric(self, name: str) -> float:
        url = f'http://127.0.0.1:{self._port}/metrics'
        with urllib.request.urlopen(url, timeout=5) as response:
            text = response.read().decode()
        match = re.search(rf'^{re.escape(name)} (\S+)$', text, re.MULTILINE)
        assert match, f'no metric {name}'
        return float(match[1])

    def wait_loops(self, count: int) -> None:
        name = 'pca_loop_duration_seconds_count'
        target = self.metric(name) + count
        wait_until(f'{count} more loops', lambda: self.metric(name) >= target)


def write_config(cluster: Cluster, port: int) -> Path:
    config: dict[str, Any] = {
        'min_nodes': 1,
        'max_nodes': 3,
        'loop_interval': 1,
        'scale_up_cooldown': 3,
        'scale_down_cooldown': 5,
        'unneeded_time': 3,
        'drain_timeout': 8,
        'metrics_port': port,
        'node_template': {'cpu': '1', 'memory': '1Gi', 'pods': NODE_PODS},
        'k3d': {
            'cluster': cluster.name,
            'k3s_args': [f'--kubelet-arg=max-pods={NODE_PODS}'],
        },
    }
    path = cluster.workdir / 'config.yaml'
    path.write_text(yaml.safe_dump(config))
    return path


def command(cluster: Cluster, config: Path, *flags: str) -> list[str]:
    base = [
        sys.executable,
        '-m',
        'py_cluster_autoscaler',
        '--config',
        str(config),
    ]
    return [*base, '--kubeconfig', str(cluster.kubeconfig), *flags]


@contextmanager
def autoscaler(cluster: Cluster, config: Path, port: int) -> Iterator[Process]:
    log = cluster.workdir / 'autoscaler.log'
    with log.open('w') as output:
        process = subprocess.Popen(
            command(cluster, config),
            stdout=output,
            stderr=output,
            env=cluster.env,
        )
        try:
            running = Process(port, log)
            wait_until('autoscaler start', lambda: 'Started' in running.log)
            yield running
            process.terminate()
            assert process.wait(timeout=60) == 0, (
                'SIGTERM must stop the process cleanly'
            )
        finally:
            process.kill()
            process.wait()
            print(log.read_text())


def set_pdb(cluster: Cluster, max_unavailable: int) -> None:
    pdb = {
        'apiVersion': 'policy/v1',
        'kind': 'PodDisruptionBudget',
        'metadata': {'name': 'load', 'namespace': 'default'},
        'spec': {
            'maxUnavailable': max_unavailable,
            'selector': {'matchLabels': {'app': 'load'}},
        },
    }
    cluster.kubectl('apply', '-f', '-', stdin=json.dumps(pdb))


def pod_uids(cluster: Cluster) -> set[str]:
    return {
        p['metadata']['uid']
        for p in cluster.get('pods', '-l', 'app=load')['items']
    }


def test_full_cycle() -> None:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port: int = sock.getsockname()[1]

    with k3d_cluster(max_pods=SERVER_PODS) as cluster:
        server_container = cluster.containers()[cluster.server]
        server_uid = cluster.get('node', cluster.server)['metadata']['uid']
        config = write_config(cluster, port)

        free = cluster.free_server_slots()
        replicas = free + NODE_PODS + 3
        expected_nodes = ceil((replicas - free) / NODE_PODS)
        step(
            f'{free} free slots, {replicas} pods: '
            f'expecting {expected_nodes} new nodes'
        )
        assert free > 0
        set_pdb(cluster, max_unavailable=0)
        cluster.deploy_load(replicas)

        def pending() -> int:
            pods = cluster.get('pods', '-l', 'app=load')['items']
            conditions = [
                c for p in pods for c in p['status'].get('conditions', [])
            ]
            return sum(c.get('reason') == 'Unschedulable' for c in conditions)

        wait_until('unschedulable pods', lambda: pending() == replicas - free)

        step('dry-run changes nothing')
        before = cluster.containers()
        dry_run = subprocess.run(
            command(cluster, config, '--dry-run', '--once'),
            capture_output=True,
            text=True,
            timeout=60,
            env=cluster.env,
        )
        assert dry_run.returncode == 0, dry_run.stderr
        assert (
            f'[dry-run] would add {expected_nodes} node(s)' in dry_run.stderr
        )
        assert cluster.containers() == before
        assert cluster.managed_nodes() == set()

        with autoscaler(cluster, config, port) as process:
            step('scale-up')
            wait_until(
                'all pods are ready', lambda: cluster.load_is_ready(replicas))
            nodes = cluster.managed_nodes()
            assert len(nodes) == expected_nodes
            assert set(cluster.containers()) == nodes | {cluster.server}

            step('further loops add nothing')
            process.wait_loops(6)
            assert cluster.managed_nodes() == nodes
            assert (
                process.metric('pca_scale_up_total{result="success"}')
                == expected_nodes
            )

            step('a blocking PDB makes the drain time out')
            replicas = (
                free + NODE_PODS
            )  # the pods of either node now fit elsewhere
            cluster.scale_load(replicas)
            assert all(
                cluster.pods_on(node)
                for node in nodes
            )
            uids = pod_uids(cluster)
            failed = wait_until(
                'drain timeout',
                lambda: re.search(
                    r'Cannot remove node (\S+), .*timed out after 8s',
                    process.log,
                ),
            )
            assert failed
            wait_until(
                'the node is schedulable again',
                lambda: (
                    not cluster.get('node', failed[1])['spec'].get(
                        'unschedulable')
                ),
            )
            assert cluster.managed_nodes() == nodes
            assert set(cluster.containers()) == nodes | {cluster.server}
            assert pod_uids(cluster) == uids
            assert process.metric('pca_scale_down_total{result="failed"}') >= 1

            step('the PDB allows eviction, so one node is removed')
            set_pdb(cluster, max_unavailable=1)
            wait_until(
                'a node is removed', lambda: len(cluster.managed_nodes()) == 1)
            [remaining] = cluster.managed_nodes()
            assert remaining in nodes
            assert set(cluster.containers()) == {remaining, cluster.server}
            wait_until(
                'evicted pods run elsewhere',
                lambda: cluster.load_is_ready(replicas),
            )

            step('the minimum is kept although the last node is not needed')
            cluster.scale_load(1)
            process.wait_loops(
                15)  # longer than unneeded_time and scale_down_cooldown
            assert cluster.managed_nodes() == {remaining}
            assert (
                process.metric('pca_scale_down_total{result="success"}') == 1
            )
            assert process.metric('pca_loop_errors_total') == 0

        step('the server was not touched')
        assert cluster.containers()[cluster.server] == server_container
        server = cluster.get('node', cluster.server)
        assert server['metadata']['uid'] == server_uid
        assert not server['spec'].get('unschedulable')
