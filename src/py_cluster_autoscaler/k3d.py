"""Node provider that runs the k3d CLI."""

import json
import logging
import re
import secrets
import subprocess
from collections.abc import Callable, Collection
from datetime import datetime
from typing import Any

from py_cluster_autoscaler.config import K3dConfig
from py_cluster_autoscaler.interfaces import (
    DeletionUnconfirmedError,
    Instance,
    ProviderError,
)
from py_cluster_autoscaler.model import MANAGED_LABEL

log = logging.getLogger(__name__)

type Runner = Callable[[list[str]], str]


class K3dProvider:
    """Manages the agents k3d-<cluster>-<pool>-<id>-0 of one cluster."""

    def __init__(
            self, config: K3dConfig, runner: Runner | None = None) -> None:
        self._config = config
        self._run = runner or self._run_k3d
        self._prefix = f'{config.cluster}-{config.pool}'
        # The id has no hyphens, so pool "a" cannot match the nodes of
        # pool "a-b".
        self._name_pattern = re.compile(
            rf'k3d-{re.escape(self._prefix)}-[a-z0-9]+-0')

    def list_instances(self) -> list[Instance]:
        return [
            Instance(
                entry['name'],
                datetime.fromisoformat(entry['created']).timestamp(),
            )
            for entry in self._list_cluster()
            if self._is_managed(entry)
        ]

    def create_instance(self) -> str:
        name = f'{self._prefix}-{secrets.token_hex(5)}'
        command = ['k3d', 'node', 'create', name]
        command += ['--cluster', self._config.cluster, '--role', 'agent']
        command += ['--k3s-node-label', f'{MANAGED_LABEL}=true']
        for arg in self._config.k3s_args:
            command += ['--k3s-arg', arg]
        self._run(command)
        return f'k3d-{name}-0'  # k3d adds its prefix and a replica number

    def delete_instance(self, name: str) -> None:
        if not self.owns_name(name):
            raise ProviderError(
                f'refusing to delete {name}: not a managed name')
        entry = next(
            (
                e
                for e in self._list_cluster()
                if e['name'] == name
            ), None
        )
        if entry is None:
            log.info('Instance %s is already gone', name)
            return
        if not self._is_managed(entry):
            raise ProviderError(
                f'refusing to delete {name}: not a managed instance')

        try:
            self._run(['k3d', 'node', 'delete', name])
        except ProviderError as error:
            log.warning(
                'Deleting %s reported an error, checking the result: %s',
                name,
                error,
            )
        # k3d may exit with 0 even if the container was not removed.
        try:
            left = {e['name'] for e in self._list_cluster()}
        except ProviderError as error:
            raise DeletionUnconfirmedError(
                f'cannot confirm deletion of {name}: {error}') from error
        if name in left:
            raise ProviderError(f'instance {name} still exists after deletion')

    def owns_name(self, name: str) -> bool:
        return self._name_pattern.fullmatch(name) is not None

    def check_cluster(self, node_names: Collection[str]) -> None:
        servers = {
            e['name']
            for e in self._list_cluster()
            if e.get('role') == 'server'
        }
        if not servers & set(node_names):
            raise ProviderError(
                f'no server of k3d cluster {self._config.cluster!r} is a node '
                'of the Kubernetes cluster: kubeconfig and k3d.cluster do not '
                'match'
            )

    def _is_managed(self, entry: dict[str, Any]) -> bool:
        # The k3d tools container has no "role" key.
        return entry.get('role') == 'agent' and self.owns_name(entry['name'])

    def _list_cluster(self) -> list[dict[str, Any]]:
        """Return all containers of the configured cluster."""
        output = self._run(['k3d', 'node', 'list', '-o', 'json'])
        try:
            entries = [
                entry
                for entry in json.loads(output) or []
                if (entry.get('runtimeLabels') or {}).get('k3d.cluster')
                == self._config.cluster
            ]
        except (ValueError, AttributeError, TypeError) as error:
            raise ProviderError(f'cannot parse k3d output: {error}') from error
        # Without a server this is another Docker host or a deleted
        # cluster. Treating the list as valid would make every managed
        # node look gone.
        if not any(
            entry.get('role') == 'server'
            for entry in entries
        ):
            raise ProviderError(
                f'k3d cluster {self._config.cluster!r} has no server '
                'in the list'
            )
        return entries

    def _run_k3d(self, command: list[str]) -> str:
        action = ' '.join(command[:3])
        try:
            result = subprocess.run(  # noqa: S603 - fixed argument list, no shell
                command,
                capture_output=True,
                text=True,
                check=True,
                timeout=self._config.command_timeout,
            )
        except subprocess.CalledProcessError as error:
            details = error.stderr.strip()[-500:]
            raise ProviderError(
                f'{action} exited with {error.returncode}: {details}'
            ) from error
        except subprocess.TimeoutExpired as error:
            raise ProviderError(
                f'{action} timed out after {error.timeout:g}s') from error
        except OSError as error:
            raise ProviderError(f'cannot run k3d: {error}') from error
        return result.stdout
