from typing import Any

import pytest

from py_cluster_autoscaler.model import (
    Node,
    Pod,
    Resources,
    effective_request,
    unsupported_reason,
)

MI = 1024**2


def container(
        cpu: str | None = None,
        memory: str | None = None,
        **extra: Any,
) -> dict[str, Any]:
    requests = {
        k: v for k, v in (('cpu', cpu), ('memory', memory)) if v is not None
    }
    return {'name': 'c', 'resources': {'requests': requests}} | extra


def pod_json(**spec: Any) -> dict[str, Any]:
    return {
        'metadata': {'namespace': 'default', 'name': 'web', 'uid': '1'},
        'spec': {'containers': [container('100m')]} | spec,
        'status': {'phase': 'Pending'},
    }


def test_containers_are_summed_and_missing_requests_are_zero() -> None:
    spec = {
        'containers': [
            container('100m', '64Mi'),
            container('1'),
            {'name': 'none'},
        ]
    }
    assert effective_request(spec) == Resources(1100, 64 * MI, 1)


def test_fractions_of_a_millicore_round_up() -> None:
    assert effective_request({'containers': [container('100u')]}).cpu == 1


def test_large_init_container_sets_the_request() -> None:
    spec = {
        'initContainers': [
            container('500m', '10Mi'),
            container('300m', '20Mi'),
        ],
        'containers': [container('200m', '15Mi')],
    }
    assert effective_request(spec) == Resources(500, 20 * MI, 1)


def test_sidecars_add_to_main_containers_and_to_later_init_containers() -> (
    None
):
    sidecar = container('100m', restartPolicy='Always')
    spec = {
        'initContainers': [container('250m'), sidecar, container('300m')],
        'containers': [container('200m')],
    }
    assert (
        effective_request(spec).cpu == 400
    )  # 300m init + 100m sidecar > 200m + 100m
    spec['containers'] = [container('350m')]
    assert effective_request(spec).cpu == 450


def test_overhead_is_added() -> None:
    spec = {
        'containers': [container('100m', '1Mi')],
        'overhead': {'cpu': '50m', 'memory': '2Mi'},
    }
    assert effective_request(spec) == Resources(150, 3 * MI, 1)


REQUIRED = 'requiredDuringSchedulingIgnoredDuringExecution'
PREFERRED = 'preferredDuringSchedulingIgnoredDuringExecution'


@pytest.mark.parametrize(
    ('spec', 'reason'),
    [
        ({'nodeSelector': {'a': 'b'}}, 'node_selector'),
        (
            {
                'affinity': {
                    'nodeAffinity': {REQUIRED: {'nodeSelectorTerms': []}}
                }
            },
            'node_affinity',
        ),
        ({'affinity': {'podAffinity': {REQUIRED: [{}]}}}, 'pod_affinity'),
        ({'affinity': {'podAntiAffinity': {REQUIRED: [{}]}}}, 'pod_affinity'),
        (
            {
                'topologySpreadConstraints': [
                    {'whenUnsatisfiable': 'DoNotSchedule'}
                ]
            },
            'topology_spread',
        ),
        ({'containers': [container(ports=[{'hostPort': 80}])]}, 'host_port'),
        ({'volumes': [{'name': 'v', 'persistentVolumeClaim': {}}]}, 'volume'),
        ({'volumes': [{'name': 'v', 'ephemeral': {}}]}, 'volume'),
        ({'resourceClaims': [{'name': 'gpu'}]}, 'resource_claims'),
        ({'resources': {'requests': {'cpu': '1'}}}, 'pod_level_resources'),
        (
            {
                'containers': [
                    {
                        'name': 'c',
                        'resources': {'requests': {'nvidia.com/gpu': '1'}},
                    }
                ]
            },
            'extended_resource',
        ),
        ({'schedulerName': 'custom'}, 'scheduler_name'),
        # Soft rules and tolerations are ignored.
        ({'affinity': {'nodeAffinity': {PREFERRED: [{}]}}}, None),
        ({'affinity': {'podAntiAffinity': {PREFERRED: [{}]}}}, None),
        (
            {
                'topologySpreadConstraints': [
                    {'whenUnsatisfiable': 'ScheduleAnyway'}
                ]
            },
            None,
        ),
        ({'tolerations': [{'operator': 'Exists'}]}, None),
        ({'volumes': [{'name': 'v', 'configMap': {}}]}, None),
        ({'schedulerName': 'default-scheduler'}, None),
    ],
)
def test_unsupported_features(
        spec: dict[str, Any], reason: str | None) -> None:
    assert unsupported_reason({'containers': [container()]} | spec) == reason


def unschedulable(reason: str = 'Unschedulable') -> dict[str, Any]:
    data = pod_json()
    data['status']['conditions'] = [
        {'type': 'PodScheduled', 'status': 'False', 'reason': reason}
    ]
    return data


def test_candidate_pod() -> None:
    assert Pod.from_api(unschedulable()).is_candidate
    assert not Pod.from_api(unschedulable('SchedulingGated')).is_candidate
    assert not Pod.from_api(pod_json()).is_candidate

    terminating = unschedulable()
    terminating['metadata']['deletionTimestamp'] = '2026-01-01T00:00:00Z'
    assert not Pod.from_api(terminating).is_candidate

    bound = unschedulable()
    bound['spec']['nodeName'] = 'node'
    assert not Pod.from_api(bound).is_candidate


def test_pod_owner_and_storage() -> None:
    data = pod_json(volumes=[{'name': 'v', 'emptyDir': {}}])
    data['metadata']['ownerReferences'] = [
        {'kind': 'Other', 'uid': 'a'},
        {'kind': 'DaemonSet', 'uid': 'b', 'controller': True},
    ]
    data['metadata']['annotations'] = {'kubernetes.io/config.mirror': 'hash'}
    pod = Pod.from_api(data)
    assert (pod.owner_kind, pod.owner_uid) == ('DaemonSet', 'b')
    assert pod.local_storage
    assert pod.mirror


def node_json(ready: str = 'True', **spec: Any) -> dict[str, Any]:
    return {
        'metadata': {
            'name': 'n',
            'labels': {'py-cluster-autoscaler/managed': 'true'},
        },
        'spec': spec,
        'status': {
            'allocatable': {'cpu': '2', 'memory': '1Mi', 'pods': '110'},
            'conditions': [{'type': 'Ready', 'status': ready}],
        },
    }


def test_node() -> None:
    node = Node.from_api(node_json())
    assert node.allocatable == Resources(2000, MI, 110)
    assert node.has_managed_label
    assert node.joined
    assert node.accepts_pods
    assert not Node.from_api(node_json(ready='Unknown')).accepts_pods
    assert not Node.from_api(node_json(unschedulable=True)).accepts_pods


@pytest.mark.parametrize(
    ('key', 'effect', 'joined', 'accepts'),
    [
        ('node.kubernetes.io/not-ready', 'NoSchedule', False, False),
        (
            'node.cloudprovider.kubernetes.io/uninitialized',
            'NoSchedule',
            False,
            False,
        ),
        ('dedicated', 'NoSchedule', True, False),
        ('dedicated', 'NoExecute', True, False),
        ('dedicated', 'PreferNoSchedule', True, True),
    ],
)
def test_node_taints(
        key: str, effect: str, joined: bool, accepts: bool) -> None:
    node = Node.from_api(node_json(taints=[{'key': key, 'effect': effect}]))
    assert (node.joined, node.accepts_pods) == (joined, accepts)


@pytest.mark.parametrize('role', ['control-plane', 'master', 'etcd'])
def test_control_plane_is_never_managed(role: str) -> None:
    data = node_json()
    data['metadata']['labels'][f'node-role.kubernetes.io/{role}'] = 'true'
    assert not Node.from_api(data).has_managed_label
