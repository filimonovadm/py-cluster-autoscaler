"""The k3d provider.

The fixture is real output of k3d v5.9.0 with the cluster renamed and
the token replaced.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from py_cluster_autoscaler.config import K3dConfig
from py_cluster_autoscaler.interfaces import (
    DeletionUnconfirmedError,
    ProviderError,
)
from py_cluster_autoscaler.k3d import K3dProvider

FIXTURE = Path(__file__).parent / 'fixtures' / 'k3d-node-list.json'
MANAGED = 'k3d-demo-pca-abc123-0'
SERVER = 'k3d-demo-server-0'


class FakeK3d:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = json.loads(FIXTURE.read_text())
        self.commands: list[list[str]] = []
        self.delete_works = True
        self.delete_error: ProviderError | None = None
        self.list_fails_after_delete = False

    def __call__(self, command: list[str]) -> str:
        if command == ['k3d', 'node', 'list', '-o', 'json']:
            if self.list_fails_after_delete and self.commands:
                raise ProviderError('list failed')
            return json.dumps(self.entries)
        self.commands.append(command)
        if command[2] == 'delete' and self.delete_works:
            self.entries = [
                e
                for e in self.entries
                if e['name'] != command[3]
            ]
        if self.delete_error:
            raise self.delete_error
        return ''

    def add(
            self,
            name: str,
            role: str = 'agent',
            cluster: str = 'demo',
    ) -> None:
        template = next(
            e
            for e in self.entries
            if e['name'] == MANAGED
        )
        labels = template['runtimeLabels'] | {'k3d.cluster': cluster}
        self.entries.append(
            template | {'name': name, 'role': role, 'runtimeLabels': labels})


@pytest.fixture
def k3d() -> FakeK3d:
    return FakeK3d()


@pytest.fixture
def provider(k3d: FakeK3d) -> K3dProvider:
    return K3dProvider(
        K3dConfig(cluster='demo', k3s_args=('--kubelet-arg=max-pods=4',)), k3d)


def test_fixture_has_an_entry_without_role_and_no_real_token(
        k3d: FakeK3d) -> None:
    assert [
        e['name']
        for e in k3d.entries
        if 'role' not in e
    ] == [
        'k3d-demo-tools'
    ]
    tokens = {e['runtimeLabels'].get('k3d.cluster.token') for e in k3d.entries}
    assert tokens == {'dummy-token', None}


def test_list_returns_only_managed_instances(
        k3d: FakeK3d, provider: K3dProvider) -> None:
    k3d.add('k3d-demo-agent-0')
    k3d.add('k3d-demo-pca-other-0', cluster='other')
    k3d.add('k3d-demo-pca-xyz-0', role='server')
    k3d.add('k3d-demo-pca-extra-abc123-0')  # the pool "pca-extra"
    k3d.add('my-k3d-demo-pca-abc123-0')
    [instance] = provider.list_instances()
    assert instance.name == MANAGED
    assert instance.created == pytest.approx(
        1798149275.984692)  # 2026-12-24T21:54:35Z


def test_create_command_and_node_name(
        k3d: FakeK3d, provider: K3dProvider) -> None:
    node_name = provider.create_instance()
    [command] = k3d.commands
    name = command[3]
    assert command == [
        'k3d',
        'node',
        'create',
        name,
        '--cluster',
        'demo',
        '--role',
        'agent',
        '--k3s-node-label',
        'py-cluster-autoscaler/managed=true',
        '--k3s-arg',
        '--kubelet-arg=max-pods=4',
    ]
    assert node_name == f'k3d-{name}-0'
    assert provider.owns_name(node_name)


def test_names_are_unique(provider: K3dProvider) -> None:
    assert len({provider.create_instance() for _ in range(200)}) == 200


def test_prefix_is_not_a_regular_expression() -> None:
    provider = K3dProvider(K3dConfig(cluster='a.c'), FakeK3d())
    assert provider.owns_name('k3d-a.c-pca-1-0')
    assert not provider.owns_name('k3d-abc-pca-1-0')


def test_delete(k3d: FakeK3d, provider: K3dProvider) -> None:
    provider.delete_instance(MANAGED)
    assert k3d.commands == [['k3d', 'node', 'delete', MANAGED]]
    provider.delete_instance(MANAGED)  # already gone, so nothing to run
    assert len(k3d.commands) == 1


@pytest.mark.parametrize(
    ('name', 'role', 'cluster'),
    [
        ('k3d-demo-pca-xyz-0', 'agent', 'other'),
        ('k3d-demo-pca-xyz-0', 'server', 'demo'),
        ('k3d-demo-agent-0', 'agent', 'demo'),
        ('x-k3d-demo-pca-xyz-0', 'agent', 'demo'),
        ('k3d-demo-pca-xyz-01', 'agent', 'demo'),
        ('k3d-demo-pca-xyz-0\n', 'agent', 'demo'),
        (SERVER, 'server', 'demo'),
    ],
)
def test_delete_never_touches_unmanaged_instances(
        k3d: FakeK3d,
        provider: K3dProvider,
        name: str,
        role: str,
        cluster: str,
) -> None:
    k3d.add(name, role, cluster)
    if cluster == 'demo':
        with pytest.raises(ProviderError, match='refusing'):
            provider.delete_instance(name)
    else:
        provider.delete_instance(
            name)  # invisible for this cluster: treated as absent
    assert k3d.commands == []


def test_silent_deletion_failure_is_detected(
        k3d: FakeK3d, provider: K3dProvider) -> None:
    k3d.delete_works = False
    with pytest.raises(ProviderError, match='still exists'):
        provider.delete_instance(MANAGED)


def test_reported_error_is_ignored_if_the_instance_is_gone(
        k3d: FakeK3d, provider: K3dProvider) -> None:
    k3d.delete_error = ProviderError('timed out')
    provider.delete_instance(MANAGED)


def test_deletion_that_cannot_be_confirmed(
        k3d: FakeK3d, provider: K3dProvider) -> None:
    k3d.list_fails_after_delete = True
    with pytest.raises(DeletionUnconfirmedError):
        provider.delete_instance(MANAGED)


def test_list_without_a_server_is_an_error(
        k3d: FakeK3d, provider: K3dProvider) -> None:
    k3d.entries = [
        e
        for e in k3d.entries
        if e['name'] != SERVER
    ]
    with pytest.raises(ProviderError, match='no server'):
        provider.list_instances()


@pytest.mark.parametrize('output', ['', 'not json', 'null', '{}', '["x"]'])
def test_unusable_output_is_an_error(output: str) -> None:
    provider = K3dProvider(K3dConfig(cluster='demo'), lambda _: output)
    with pytest.raises(ProviderError):
        provider.list_instances()


def test_cluster_check(provider: K3dProvider) -> None:
    provider.check_cluster({SERVER, 'another'})
    with pytest.raises(ProviderError, match='do not match'):
        provider.check_cluster({'kind-control-plane'})


def fake_binary(tmp_path: Path, script: str) -> None:
    binary = tmp_path / 'k3d'
    binary.write_text(f'#!/bin/sh\n{script}\n')
    binary.chmod(0o755)


@pytest.mark.parametrize(
    ('script', 'timeout', 'message'),
    [
        # A long timeout: under load even a script that exits at once
        # may need a while to start.
        ('echo broken >&2; exit 3', 30, 'exited with 3: broken'),
        ('exec sleep 5', 0.5, 'timed out'),
    ],
)
def test_command_failures(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        script: str,
        timeout: float,
        message: str,
) -> None:
    fake_binary(tmp_path, script)
    monkeypatch.setenv('PATH', f'{tmp_path}:/bin:/usr/bin')
    provider = K3dProvider(K3dConfig(cluster='demo', command_timeout=timeout))
    with pytest.raises(ProviderError, match=message):
        provider.list_instances()


def test_missing_binary(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('PATH', str(tmp_path))
    with pytest.raises(ProviderError, match='cannot run k3d'):
        K3dProvider(K3dConfig(cluster='demo')).list_instances()
