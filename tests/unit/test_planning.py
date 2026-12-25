from dataclasses import replace

import pytest
from unit.helpers import GI, TEMPLATE, managed, pending, running, server

from py_cluster_autoscaler.interfaces import Instance
from py_cluster_autoscaler.model import Node, Pod, Resources
from py_cluster_autoscaler.planning import (
    new_node_capacity,
    plan_scale_up,
    utilization,
)


def nodes_to_add(
        pods: list[Pod],
        nodes: list[Node] | None = None,
        upcoming: int = 0,
) -> int:
    instances = [Instance(f'up-{i}', 0) for i in range(upcoming)]
    return plan_scale_up(pods, nodes or [], instances, TEMPLATE).nodes_to_add


@pytest.mark.parametrize(
    ('count', 'cpu', 'memory', 'expected'),
    [
        (4, 500, 0, 1),  # exactly 2000m
        (5, 500, 0, 2),  # CPU is the limit
        (4, 100, GI, 1),  # exactly 4Gi
        (5, 100, GI, 2),  # memory is the limit
        (10, 0, 0, 1),  # exactly 10 pod slots
        (11, 0, 0, 2),  # pod slots are the limit
        (0, 0, 0, 0),
    ],
)
def test_each_resource_can_be_the_limit(
        count: int, cpu: int, memory: int, expected: int) -> None:
    assert (
        nodes_to_add([pending(f'p{i}', cpu, memory) for i in range(count)])
        == expected
    )


def test_large_pods_are_placed_first() -> None:
    # In the given order first-fit would need 3 nodes: 500+500, 1500 and
    # 1500.
    pods = [
        pending(f'p{i}', cpu) for i, cpu in enumerate([500, 500, 1500, 1500])
    ]
    assert nodes_to_add(pods) == 2


def test_free_capacity_makes_a_new_node_unnecessary() -> None:
    node = server(1000, GI, 10)
    pods = [running('old', node.name, 500), pending('a', 500)]
    assert nodes_to_add(pods, [node]) == 0
    assert nodes_to_add([*pods, pending('b', 500)], [node]) == 1


def test_unusable_nodes_give_no_free_capacity() -> None:
    base = managed('n')
    for node in (
        replace(base, ready=False),
        replace(base, unschedulable=True),
        replace(base, taints=(('dedicated', 'NoSchedule'),)),
    ):
        assert nodes_to_add([pending('a')], [node]) == 1


def test_upcoming_nodes_are_used_before_new_ones() -> None:
    pods = [pending(f'p{i}', 2000) for i in range(3)]
    assert nodes_to_add(pods, upcoming=2) == 1
    assert nodes_to_add(pods, upcoming=3) == 0


def test_terminating_pod_still_uses_capacity_and_completed_does_not() -> None:
    node = server(1000, GI, 10)
    old = running('old', node.name, 1000)
    assert (
        nodes_to_add(
            [replace(old, terminating=True), pending('a', 500)], [node])
        == 1
    )
    assert (
        nodes_to_add(
            [replace(old, phase='Succeeded'), pending('a', 500)], [node])
        == 0
    )


def test_too_large_and_unsupported_pods_are_ignored() -> None:
    pods = [
        pending('big', 5000),
        pending('gpu', 1, unsupported='volume'),
        pending('ok', 100),
    ]
    plan = plan_scale_up(pods, [], [], TEMPLATE)
    assert plan.nodes_to_add == 1
    assert [
        pod.name
        for pod in plan.helpable
    ] == ['ok']
    assert {
        pod.name: reason
        for pod, reason in plan.ignored
    } == {
        'big': 'too_large',
        'gpu': 'volume',
    }


def test_template_larger_than_the_real_node() -> None:
    real = Resources(1000, 8 * GI, 10)
    expected = Resources(1000, 4 * GI, 10)
    assert new_node_capacity(TEMPLATE, [managed('n', real)], []) == expected
    assert (
        new_node_capacity(TEMPLATE, [managed('n', real, ready=False)], [])
        == TEMPLATE
    )


def test_daemon_sets_are_subtracted_once() -> None:
    def daemon(name: str, node: str, owner: str, cpu: int) -> Pod:
        return running(
            name, node, cpu, GI, owner_kind='DaemonSet', owner_uid=owner)

    pods = [
        daemon('log-a', 'a', 'log', 100),
        daemon('log-b', 'b', 'log', 100),
        daemon('net-a', 'a', 'net', 200),
    ]
    assert new_node_capacity(TEMPLATE, [], pods) == Resources(1700, 2 * GI, 8)


def test_utilization_ignores_daemon_set_mirror_and_completed_pods() -> None:
    node = managed('n')
    pods = [
        running('cpu', 'n', 500),
        running('mem', 'n', 0, 2 * GI),
        running('daemon', 'n', 2000, owner_kind='DaemonSet'),
        running('mirror', 'n', 2000, mirror=True),
        running('done', 'n', 2000, phase='Succeeded'),
        running('other', 'elsewhere', 2000),
    ]
    assert utilization(node, pods) == 0.5  # memory 2Gi of 4Gi, CPU only 0.25
