"""Configuration file loading and validation."""

import math
import re
from collections.abc import Mapping
from dataclasses import MISSING, Field, dataclass, fields
from pathlib import Path
from typing import Any

import yaml

from py_cluster_autoscaler.model import Resources


class ConfigError(Exception):
    """The configuration is invalid."""


@dataclass(frozen=True)
class K3dConfig:
    cluster: str
    pool: str = 'pca'
    k3s_args: tuple[str, ...] = ()
    command_timeout: float = 120


@dataclass(frozen=True)
class Config:
    """All durations are in seconds."""

    max_nodes: int
    node_template: Resources
    k3d: K3dConfig
    provider: str = 'k3d'
    min_nodes: int = 0
    loop_interval: float = 10
    scale_up_cooldown: float = 30
    scale_down_cooldown: float = 300
    unneeded_time: float = 300
    utilization_threshold: float = 0.5
    provisioning_timeout: float = 180
    drain_timeout: float = 120
    metrics_port: int = 8080
    dry_run: bool = False


def load_config(path: Path) -> Config:
    try:
        raw = yaml.safe_load(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
        raise ConfigError(f'cannot read {path}: {error}') from error
    return parse_config(raw)


def parse_config(raw: object) -> Config:
    data = _section(raw, 'config', fields(Config))

    k3d = _section(data['k3d'], 'k3d', fields(K3dConfig))
    args = k3d.get('k3s_args', [])
    if not isinstance(args, list) or not all(
        isinstance(arg, str) for arg in args
    ):
        raise ConfigError('k3d.k3s_args must be a list of strings')
    k3d['k3s_args'] = tuple(args)
    for key in ('cluster', 'pool'):
        value = k3d.get(key, K3dConfig.pool)
        # Both become parts of a container name and a Kubernetes node
        # name.
        if not isinstance(value, str) or not re.fullmatch(
            r'[a-z0-9]([a-z0-9-]*[a-z0-9])?', value):
            raise ConfigError(
                f'k3d.{key} must contain only a-z, 0-9 and inner hyphens')
    if len(k3d['cluster']) + len(k3d.get('pool', K3dConfig.pool)) > 45:
        raise ConfigError(
            'k3d.cluster and k3d.pool are too long for a node name')
    _number(k3d, 'command_timeout', 'k3d.', positive=True)

    if data.get('provider', 'k3d') != 'k3d':
        raise ConfigError("provider must be 'k3d'")
    for key in ('min_nodes', 'max_nodes'):
        _number(data, key, whole=True)
    for key in ('scale_up_cooldown', 'scale_down_cooldown', 'unneeded_time'):
        _number(data, key)
    for key in ('loop_interval', 'provisioning_timeout', 'drain_timeout'):
        _number(data, key, positive=True)
    _number(data, 'utilization_threshold', maximum=1)
    _number(data, 'metrics_port', whole=True, positive=True, maximum=65535)
    if not isinstance(data.get('dry_run', False), bool):
        raise ConfigError('dry_run must be true or false')

    data |= {
        'node_template': _node_template(data['node_template']),
        'k3d': K3dConfig(**k3d),
    }
    config = Config(**data)
    if config.min_nodes > config.max_nodes:
        raise ConfigError('min_nodes must not be greater than max_nodes')
    return config


def _section(
        raw: object,
        name: str,
        allowed: tuple[Field[Any], ...],
) -> dict[str, Any]:
    """Check that raw is a mapping with the right keys.

    All required keys must be there, and no unknown ones.
    """
    if not isinstance(raw, Mapping):
        raise ConfigError(f'{name} must be a mapping')
    if unknown := sorted(
        str(key) for key in set(raw) - {f.name for f in allowed}
    ):
        raise ConfigError(f'unknown key in {name}: {", ".join(unknown)}')
    if missing := [
        f.name for f in allowed if f.default is MISSING and f.name not in raw
    ]:
        raise ConfigError(f'missing key in {name}: {", ".join(missing)}')
    return dict(raw)


def _number(
        data: Mapping[str, Any],
        key: str,
        prefix: str = '',
        *,
        whole: bool = False,
        positive: bool = False,
        maximum: float = math.inf,
) -> None:
    if key not in data:
        return
    value = data[key]
    kind = int if whole else (int, float)
    if (
        isinstance(value, bool)
        or not isinstance(value, kind)
        or not math.isfinite(value)
    ):
        raise ConfigError(
            f'{prefix}{key} must be a{" whole" if whole else ""} number')
    if value < 0 or (positive and value == 0) or value > maximum:
        limits = f'{"greater than" if positive else "at least"} 0'
        if maximum != math.inf:
            limits += f' and at most {maximum:g}'
        raise ConfigError(f'{prefix}{key} must be {limits}, got {value}')


def _node_template(raw: object) -> Resources:
    keys = {'cpu', 'memory', 'pods'}
    if not isinstance(raw, Mapping) or set(raw) != keys:
        raise ConfigError(
            'node_template must have exactly these keys: cpu, memory, pods')
    _number(raw, 'pods', 'node_template.', whole=True, positive=True)
    try:
        template = Resources.parse(raw, pods=raw['pods'])
    except (ValueError, ArithmeticError) as error:
        raise ConfigError(f'node_template: {error}') from error
    if template.cpu <= 0 or template.memory <= 0:
        raise ConfigError(
            'node_template.cpu and node_template.memory must be greater than 0'
        )
    return template
