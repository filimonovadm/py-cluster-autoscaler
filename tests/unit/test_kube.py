import json
from types import SimpleNamespace
from typing import Any

import pytest
import urllib3
from kubernetes import client
from unit.helpers import make_pod

from py_cluster_autoscaler.interfaces import KubeError
from py_cluster_autoscaler.kube import KubeClient


class FakeApi:
    """Stands in for CoreV1Api.

    Any method not defined here, such as a pod delete, fails.
    """

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple[Any, ...]] = []

    def _record(self, *call: Any) -> None:
        self.calls.append(call)
        if self.error:
            raise self.error

    def list_pod_for_all_namespaces(self, **options: Any) -> SimpleNamespace:
        self._record('list_pods', options.get('field_selector'))
        return SimpleNamespace(data=json.dumps({'items': []}))

    def patch_node(self, name: str, body: Any, **_: Any) -> None:
        self._record('patch', name, body)

    def delete_node(self, name: str, **_: Any) -> None:
        self._record('delete', name)

    def create_namespaced_pod_eviction(
            self, name: str, namespace: str, body: Any, **_: Any) -> None:
        self._record('evict', name, namespace, body)


def test_cordon_and_uncordon_are_single_patches() -> None:
    api = FakeApi()
    KubeClient(api).cordon('n')
    KubeClient(api).uncordon('n')
    annotation = 'py-cluster-autoscaler/cordoned'
    assert api.calls == [
        (
            'patch',
            'n',
            {
                'metadata': {'annotations': {annotation: 'true'}},
                'spec': {'unschedulable': True},
            },
        ),
        (
            'patch',
            'n',
            {
                'metadata': {'annotations': {annotation: None}},
                'spec': {'unschedulable': None},
            },
        ),
    ]


def test_eviction_uses_policy_v1_and_the_pod_uid() -> None:
    api = FakeApi()
    assert KubeClient(api).evict(make_pod('web'))
    [(_, name, namespace, body)] = api.calls
    assert (name, namespace) == ('web', 'default')
    assert (body['apiVersion'], body['kind']) == ('policy/v1', 'Eviction')
    assert body['deleteOptions'] == {'preconditions': {'uid': 'uid-web'}}


@pytest.mark.parametrize(
    ('status', 'result'), [(429, False), (404, True), (409, True)])
def test_expected_eviction_errors(status: int, result: bool) -> None:
    api = FakeApi(client.ApiException(status=status))
    assert KubeClient(api).evict(make_pod('web')) is result


def test_other_errors_become_kube_errors() -> None:
    with pytest.raises(KubeError, match='500'):
        KubeClient(FakeApi(client.ApiException(status=500))).evict(
            make_pod('web'))
    with pytest.raises(KubeError, match='unreachable'):
        KubeClient(
            FakeApi(urllib3.exceptions.HTTPError('refused'))).list_pods()


def test_deleting_a_missing_node_is_fine() -> None:
    KubeClient(FakeApi(client.ApiException(status=404))).delete_node('n')
    with pytest.raises(KubeError):
        KubeClient(FakeApi(client.ApiException(status=403))).delete_node('n')


def test_pods_can_be_listed_by_node() -> None:
    api = FakeApi()
    KubeClient(api).list_pods('n')
    KubeClient(api).list_pods()
    assert api.calls == [('list_pods', 'spec.nodeName=n'), ('list_pods', None)]
