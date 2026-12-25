"""Wiring of the command line. The parts have their own tests."""

from collections.abc import Collection
from pathlib import Path

import pytest
from unit.helpers import Clock, FakeCluster, pending, server

from py_cluster_autoscaler import cli
from py_cluster_autoscaler.interfaces import ProviderError
from py_cluster_autoscaler.kube import KubeClient

EXAMPLE = Path(__file__).parents[2] / 'examples' / 'config.yaml'


@pytest.fixture
def cluster(monkeypatch: pytest.MonkeyPatch) -> FakeCluster:
    """A cluster with a pod that needs a new node."""
    fake = FakeCluster(Clock())
    fake.add_node(server())
    fake.add_pods(pending('web'))
    monkeypatch.setattr(KubeClient, 'connect', lambda _: fake)
    monkeypatch.setattr(cli, 'K3dProvider', lambda _: fake)
    return fake


def run(*flags: str) -> object:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(
            [
                '--config',
                str(EXAMPLE),
                '--kubeconfig',
                'unused',
                '--once',
                *flags,
            ]
        )
    return exit_info.value.code


def test_once_runs_one_loop(cluster: FakeCluster) -> None:
    assert run() == 0
    assert cluster.calls == ['create_instance']


def test_dry_run_flag_overrides_the_config(cluster: FakeCluster) -> None:
    assert run('--dry-run') == 0
    assert cluster.calls == []


def test_once_reports_a_failed_loop(cluster: FakeCluster) -> None:
    cluster.errors['list_instances'] = ProviderError('boom')
    assert run() == 1


def test_wrong_cluster_stops_the_start(
        cluster: FakeCluster, monkeypatch: pytest.MonkeyPatch) -> None:
    checked: list[set[str]] = []

    def check_cluster(node_names: Collection[str]) -> None:
        checked.append(set(node_names))
        raise ProviderError('do not match')

    monkeypatch.setattr(cluster, 'check_cluster', check_cluster)
    assert run() == 'error: do not match'
    assert checked == [{'k3d-demo-server-0'}]
    assert cluster.calls == []
