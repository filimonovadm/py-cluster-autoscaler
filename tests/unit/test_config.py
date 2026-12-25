from pathlib import Path
from typing import Any

import pytest

from py_cluster_autoscaler import cli
from py_cluster_autoscaler.config import ConfigError, load_config, parse_config
from py_cluster_autoscaler.kube import KubeClient
from py_cluster_autoscaler.model import Resources

EXAMPLE = Path(__file__).parents[2] / 'examples' / 'config.yaml'


def valid(**changes: Any) -> dict[str, Any]:
    return {
        'max_nodes': 3,
        'node_template': {'cpu': '1500m', 'memory': '1Gi', 'pods': 20},
        'k3d': {'cluster': 'demo'},
    } | changes


def test_example_is_valid() -> None:
    assert load_config(EXAMPLE).k3d.cluster == 'pca-demo'


def test_values_are_parsed() -> None:
    config = parse_config(
        valid(k3d={'cluster': 'demo', 'k3s_args': ['--a=b']}))
    assert config.node_template == Resources(1500, 1024**3, 20)
    assert config.k3d.k3s_args == ('--a=b',)


@pytest.mark.parametrize(
    ('changes', 'message'),
    [
        ({'min_nodes': 4}, 'min_nodes must not be greater'),
        ({'min_nodes': -1}, 'min_nodes must be at least 0'),
        ({'max_nodes': 1.5}, 'max_nodes must be a whole number'),
        ({'max_nodes': True}, 'max_nodes must be a whole number'),
        ({'scale_up_cooldown': -1}, 'scale_up_cooldown must be at least 0'),
        ({'unneeded_time': -0.1}, 'unneeded_time must be at least 0'),
        ({'unneeded_time': float('nan')}, 'unneeded_time must be a number'),
        ({'drain_timeout': 0}, 'drain_timeout must be greater than 0'),
        ({'drain_timeout': '10s'}, 'drain_timeout must be a number'),
        ({'utilization_threshold': 1.1}, 'at most 1'),
        (
            {'utilization_threshold': -0.1},
            'utilization_threshold must be at least 0',
        ),
        (
            {'node_template': {'cpu': 0, 'memory': '1Gi', 'pods': 1}},
            'greater than 0',
        ),
        (
            {'node_template': {'cpu': 1, 'memory': '-1Gi', 'pods': 1}},
            'greater than 0',
        ),
        (
            {'node_template': {'cpu': 1, 'memory': '1Gi', 'pods': 0}},
            'greater than 0',
        ),
        (
            {'node_template': {'cpu': 1, 'memory': 'lots', 'pods': 1}},
            'node_template',
        ),
        ({'node_template': {'cpu': 1}}, 'exactly these keys'),
        ({'max_node': 3}, 'unknown key in config: max_node'),
        ({'k3d': {'cluster': 'demo', 'x': 1}}, 'unknown key in k3d: x'),
        ({'k3d': {}}, 'missing key in k3d: cluster'),
        ({'k3d': {'cluster': '-demo'}}, 'k3d.cluster'),
        ({'k3d': {'cluster': 'demo', 'k3s_args': '--a'}}, 'list of strings'),
        ({'provider': 'aws'}, 'provider'),
        ({'dry_run': 'yes'}, 'dry_run'),
    ],
)
def test_invalid_config(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_config(valid(**changes))


def test_empty_file_is_invalid() -> None:
    with pytest.raises(ConfigError, match='must be a mapping'):
        parse_config(None)


def test_invalid_config_stops_before_any_call(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(*_: object) -> None:
        pytest.fail('no client may be created')

    monkeypatch.setattr(KubeClient, 'connect', unexpected)
    monkeypatch.setattr(cli, 'K3dProvider', unexpected)
    path = tmp_path / 'config.yaml'
    path.write_text('max_nodes: -1\nnode_template: {}\nk3d: {cluster: demo}\n')
    with pytest.raises(SystemExit) as exit_info:
        cli.main(['--config', str(path)])
    # A string code means exit status 1 with the message on stderr.
    assert 'max_nodes must be at least 0' in str(exit_info.value.code)


def test_default_kubeconfig_is_never_used(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kubeconfig = tmp_path / '.kube' / 'config'
    kubeconfig.parent.mkdir()
    kubeconfig.write_text(
        '{apiVersion: v1, kind: Config, current-context: c,'
        ' contexts: [{name: c, context: {cluster: c, user: u}}],'
        " clusters: [{name: c, cluster: {server: 'http://127.0.0.1:1'}}],"
        ' users: [{name: u, user: {}}]}'
    )
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('KUBECONFIG', str(kubeconfig))
    monkeypatch.delenv('KUBERNETES_SERVICE_HOST', raising=False)
    with pytest.raises(SystemExit) as exit_info:
        cli.main(['--config', str(EXAMPLE)])
    assert 'pass --kubeconfig' in str(exit_info.value.code)
