"""Kubernetes API access."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import urllib3
from kubernetes import client, config

from py_cluster_autoscaler.interfaces import KubeError
from py_cluster_autoscaler.model import CORDON_ANNOTATION, Node, Pod

REQUEST_TIMEOUT = 30


class KubeClient:
    def __init__(self, api: Any) -> None:
        self._api = api

    @classmethod
    def connect(cls, kubeconfig: Path | None) -> KubeClient:
        """Use the given kubeconfig, or the pod's service account.

        The default kubeconfig is never used: acting on the wrong
        cluster is too easy.
        """
        try:
            if kubeconfig is not None:
                api_client = config.new_client_from_config(
                    config_file=str(kubeconfig), persist_config=False)
            else:
                in_cluster = client.Configuration()
                config.load_incluster_config(client_configuration=in_cluster)
                api_client = client.ApiClient(in_cluster)
        except (config.ConfigException, OSError) as error:
            hint = (
                '' if kubeconfig else ' (outside a cluster, pass --kubeconfig)'
            )
            raise KubeError(
                f'no usable Kubernetes credentials: {error}{hint}') from error
        return cls(client.CoreV1Api(api_client))

    def list_nodes(self) -> list[Node]:
        return [
            Node.from_api(item) for item in self._list(self._api.list_node)
        ]

    def list_pods(self, node_name: str | None = None) -> list[Pod]:
        options = (
            {'field_selector': f'spec.nodeName={node_name}'}
            if node_name
            else {}
        )
        items = self._list(self._api.list_pod_for_all_namespaces, **options)
        return [
            Pod.from_api(item)
            for item in items
        ]

    def cordon(self, node_name: str) -> None:
        # One PATCH: a crash cannot leave a cordon without the mark that
        # recovery looks for.
        self._patch_node(node_name, unschedulable=True, annotation='true')

    def uncordon(self, node_name: str) -> None:
        self._patch_node(node_name, unschedulable=None, annotation=None)

    def evict(self, pod: Pod) -> bool:
        body = {
            'apiVersion': 'policy/v1',
            'kind': 'Eviction',
            'metadata': {'name': pod.name, 'namespace': pod.namespace},
            # Do not evict a new pod that got the same name, as
            # StatefulSet pods do.
            'deleteOptions': {'preconditions': {'uid': pod.uid}},
        }
        try:
            _call(
                self._api.create_namespaced_pod_eviction,
                pod.name,
                pod.namespace,
                body,
            )
        except KubeError as error:
            status = _status(error)
            if status == 429:
                return False
            # 409: the pod with this UID was replaced. The drain checks
            # UIDs anyway.
            if status not in (404, 409):
                raise
        return True

    def delete_node(self, node_name: str) -> None:
        try:
            _call(self._api.delete_node, node_name)
        except KubeError as error:
            if _status(error) != 404:
                raise

    def _patch_node(
            self,
            node_name: str,
            *,
            unschedulable: bool | None,
            annotation: str | None,
    ) -> None:
        body = {
            'metadata': {'annotations': {CORDON_ANNOTATION: annotation}},
            'spec': {'unschedulable': unschedulable},
        }
        _call(self._api.patch_node, node_name, body)

    @staticmethod
    def _list(
            method: Callable[..., Any],
            **options: str,
    ) -> list[dict[str, Any]]:
        # Raw JSON is enough here and skips building thousands of client
        # model objects.
        response = _call(method, _preload_content=False, **options)
        items: list[dict[str, Any]] = json.loads(response.data)['items']
        return items


def _call(method: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return method(*args, _request_timeout=REQUEST_TIMEOUT, **kwargs)
    except client.ApiException as error:
        raise KubeError(
            f'Kubernetes API: {error.status} {error.reason}') from error
    except urllib3.exceptions.HTTPError as error:
        raise KubeError(f'Kubernetes API is unreachable: {error}') from error


def _status(error: KubeError) -> int | None:
    return getattr(error.__cause__, 'status', None)
