"""The chart, the Argo CD Application and CI, without a cluster."""

import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from py_cluster_autoscaler.config import parse_config

REPO = Path(__file__).parents[2]
CHART = REPO / 'charts' / 'py-cluster-autoscaler'
WITH_SOCKET = 'dockerSocket.enabled=true'


def helm_template(
        *settings: str,
        values: str | None = None,
) -> subprocess.CompletedProcess[str]:
    command = ['helm', 'template', 'pca', str(CHART), '--namespace', 'test']
    if values:
        command += ['--values', str(CHART / values)]
    for setting in settings:
        command += ['--set', setting]
    return subprocess.run(command, capture_output=True, text=True, timeout=30)


def render(
        *settings: str,
        values: str | None = None,
) -> dict[str, dict[str, Any]]:
    result = helm_template(*settings, values=values)
    assert result.returncode == 0, result.stderr
    documents = [
        doc
        for doc in yaml.safe_load_all(result.stdout)
        if doc
    ]
    manifests = {
        doc['kind']: doc
        for doc in documents
    }
    assert len(manifests) == len(documents)
    return manifests


@pytest.fixture(scope='module')
def manifests() -> dict[str, dict[str, Any]]:
    return render(WITH_SOCKET)


@pytest.fixture(scope='module')
def pod(manifests: dict[str, dict[str, Any]]) -> dict[str, Any]:
    spec: dict[str, Any] = manifests['Deployment']['spec']['template']['spec']
    return spec


def test_k3d_provider_without_the_socket_is_rejected() -> None:
    result = helm_template()
    assert result.returncode != 0
    assert 'The k3d provider needs the Docker socket' in result.stderr


def test_all_objects_are_rendered(
        manifests: dict[str, dict[str, Any]]) -> None:
    assert set(manifests) == {
        'ServiceAccount',
        'ConfigMap',
        'ClusterRole',
        'ClusterRoleBinding',
        'Service',
        'Deployment',
    }


def test_rbac_is_minimal(manifests: dict[str, dict[str, Any]]) -> None:
    assert manifests['ClusterRole']['rules'] == [
        {
            'apiGroups': [''],
            'resources': ['nodes'],
            'verbs': ['get', 'list', 'patch', 'delete'],
        },
        {'apiGroups': [''], 'resources': ['pods'], 'verbs': ['get', 'list']},
        {
            'apiGroups': [''],
            'resources': ['pods/eviction'],
            'verbs': ['create'],
        },
    ]
    binding = manifests['ClusterRoleBinding']
    assert (
        binding['roleRef']['name']
        == manifests['ClusterRole']['metadata']['name']
    )
    account = manifests['ServiceAccount']['metadata']
    assert binding['subjects'] == [
        {
            'kind': 'ServiceAccount',
            'name': account['name'],
            'namespace': account['namespace'],
        }
    ]


def test_deployment(
        manifests: dict[str, dict[str, Any]], pod: dict[str, Any]) -> None:
    spec = manifests['Deployment']['spec']
    assert spec['replicas'] == 1
    assert spec['strategy'] == {'type': 'Recreate'}
    assert (
        pod['serviceAccountName']
        == manifests['ServiceAccount']['metadata']['name']
    )

    [container] = pod['containers']
    assert container['readinessProbe'] and container['livenessProbe']
    assert (
        container['resources']['requests'] and container['resources']['limits']
    )
    assert {e['name'] for e in container['env']} == {
        'POD_NAME',
        'POD_NAMESPACE',
    }

    service = manifests['Service']['spec']
    assert service['selector'] == spec['template']['metadata']['labels']
    assert service['ports'][0]['targetPort'] == container['ports'][0]['name']


def test_security_context(pod: dict[str, Any]) -> None:
    assert pod['securityContext'] == {
        'runAsNonRoot': True,
        'runAsUser': 10001,
        'runAsGroup': 10001,
        'seccompProfile': {'type': 'RuntimeDefault'},
        'supplementalGroups': [0],
    }
    [container] = pod['containers']
    assert container['securityContext'] == {
        'allowPrivilegeEscalation': False,
        'readOnlyRootFilesystem': True,
        'capabilities': {'drop': ['ALL']},
    }


def test_docker_socket_mount(pod: dict[str, Any]) -> None:
    [volume] = [
        v
        for v in pod['volumes']
        if 'hostPath' in v
    ]
    assert volume['hostPath'] == {
        'path': '/var/run/docker.sock',
        'type': 'Socket',
    }
    assert volume['name'] in {
        m['name'] for m in pod['containers'][0]['volumeMounts']
    }
    assert 'node-role.kubernetes.io/control-plane' in pod['nodeSelector']


def test_socket_group_can_be_changed() -> None:
    deployment = render(WITH_SOCKET, 'dockerSocket.groupId=998')['Deployment']
    context = deployment['spec']['template']['spec']['securityContext']
    assert context['supplementalGroups'] == [998]


def test_without_the_socket_nothing_of_it_is_rendered() -> None:
    # Only a future provider could run this way, so the name is a
    # placeholder.
    deployment = render('config.provider=other')['Deployment']
    pod = deployment['spec']['template']['spec']
    assert 'supplementalGroups' not in pod['securityContext']
    assert 'nodeSelector' not in pod
    assert not [
        v
        for v in pod['volumes']
        if 'hostPath' in v
    ]


@pytest.mark.parametrize('values', [None, 'values-k3d-demo.yaml'])
def test_rendered_config_is_valid(values: str | None) -> None:
    config_map = render(WITH_SOCKET, values=values)['ConfigMap']
    assert (
        parse_config(
            yaml.safe_load(config_map['data']['config.yaml'])).k3d.cluster
        == 'pca-demo'
    )


def test_argocd_application() -> None:
    application = yaml.safe_load(
        (REPO / 'deploy' / 'argocd' / 'application.yaml').read_text())
    assert application['apiVersion'] == 'argoproj.io/v1alpha1'
    assert application['kind'] == 'Application'
    assert application['metadata']['namespace'] == 'argocd'
    spec = application['spec']
    assert spec['project']
    assert spec['destination']['server'] and spec['destination']['namespace']

    source = spec['source']
    assert (
        source['repoURL']
        == 'https://github.com/filimonovadm/py-cluster-autoscaler.git'
    )
    assert source['targetRevision']
    chart = REPO / source['path']
    assert (chart / 'Chart.yaml').is_file()
    for name in source['helm']['valueFiles']:
        assert (chart / name).is_file()
        render(values=name)


def test_workflow_is_read_only_and_pinned() -> None:
    text = (REPO / '.github' / 'workflows' / 'ci.yml').read_text()
    workflow = yaml.safe_load(text)
    assert workflow['permissions'] == {'contents': 'read'}
    steps = [
        step for job in workflow['jobs'].values() for step in job['steps']
    ]
    assert all(
        'permissions' not in job
        for job in workflow['jobs'].values()
    )
    for step in steps:
        if 'uses' in step:
            assert re.fullmatch(r'[\w./-]+@[0-9a-f]{40}', step['uses'])
    commands = {
        step['run']
        for step in steps
        if 'run' in step
    }
    assert {
        f'make {t}'
        for t in ('lint', 'test-unit', 'helm-lint', 'image', 'scan')
    } <= commands
    assert 'secrets.' not in text
    assert not re.search(r'docker (login|push)|--push', text)
