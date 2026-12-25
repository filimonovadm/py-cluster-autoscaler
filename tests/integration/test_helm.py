"""Integration B:

the autoscaler runs in the cluster, installed with the Helm chart.
"""

import os

import pytest
import yaml
from integration.cluster import REPO, Cluster, k3d_cluster, step, wait_until

NAMESPACE = 'autoscaler'
NAME = 'py-cluster-autoscaler'  # both the release and its objects
NODE_PODS = 4
SOCKET = '/var/run/docker.sock'

ALLOWED = [
    *(
        f'{verb} nodes'
        for verb in ('get', 'list', 'patch', 'delete')
    ),
    *(
        f'{verb} pods'
        for verb in ('get', 'list')
    ),
    'create pods --subresource=eviction',
]
DENIED = [
    'delete pods',
    'create pods',
    'watch pods',
    'get secrets',
    'list secrets',
    'create nodes',
    'update nodes',
    'watch nodes',
]


def can_i(cluster: Cluster, action: str) -> str:
    user = f'system:serviceaccount:{NAMESPACE}:{NAME}'
    command = (
        'auth',
        'can-i',
        *action.split(),
        '--as',
        user,
        '--all-namespaces',
    )
    return cluster.kubectl(*command, check=False).strip()


def install(cluster: Cluster, image: str) -> None:
    repository, _, tag = image.rpartition(':')
    values = {
        'image': {'repository': repository, 'tag': tag, 'pullPolicy': 'Never'},
        'dockerSocket': {'enabled': True},
        'config': {
            'max_nodes': 2,
            'loop_interval': 1,
            'scale_up_cooldown': 3,
            'node_template': {'pods': NODE_PODS},
            'k3d': {
                'cluster': cluster.name,
                'k3s_args': [f'--kubelet-arg=max-pods={NODE_PODS}'],
            },
        },
    }
    path = cluster.workdir / 'values.yaml'
    path.write_text(yaml.safe_dump(values))
    cluster.run(
        'helm',
        '--kubeconfig',
        str(cluster.kubeconfig),
        'install',
        NAME,
        str(REPO / 'charts' / NAME),
        '--namespace',
        NAMESPACE,
        '--create-namespace',
        '--values',
        str(path),
        '--wait',
        '--timeout',
        '90s',
    )


def test_in_cluster_autoscaler() -> None:
    image = os.environ.get('IMAGE')
    if not image:
        pytest.fail('set IMAGE or run make test-integration-helm')

    # Two system pods, the autoscaler, and some free slots.
    with k3d_cluster(6, '--volume', f'{SOCKET}:{SOCKET}@server:0') as cluster:
        step(f'installing the chart with {image}')
        cluster.run('k3d', 'image', 'import', '--cluster', cluster.name, image)
        install(cluster, image)

        step('RBAC')
        assert {
            action: can_i(cluster, action) for action in ALLOWED + DENIED
        } == {**dict.fromkeys(ALLOWED, 'yes'), **dict.fromkeys(DENIED, 'no')}

        free = cluster.free_server_slots()
        replicas = free + 2
        step(f'{free} free slots, {replicas} pods: expecting 1 new node')
        cluster.deploy_load(replicas)
        try:
            wait_until(
                'all pods are ready', lambda: cluster.load_is_ready(replicas))
            [node] = cluster.managed_nodes()
            assert set(cluster.containers()) == {node, cluster.server}
            assert len(cluster.pods_on(node)) == 2
        finally:
            print(
                cluster.kubectl(
                    '-n', NAMESPACE, 'logs', f'deployment/{NAME}', check=False)
            )
