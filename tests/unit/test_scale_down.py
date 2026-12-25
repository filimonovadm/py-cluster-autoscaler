from collections.abc import Callable
from dataclasses import replace

import pytest
from unit.helpers import GI, START, World, managed, pending, running, server

from py_cluster_autoscaler.interfaces import (
    DeletionUnconfirmedError,
    Instance,
    KubeError,
    ProviderError,
)
from py_cluster_autoscaler.model import CORDON_ANNOTATION, Node, Pod, Resources

REMOVED = [
    'cordon node-a',
    'evict web',
    'delete_instance node-a',
    'delete_node node-a',
]
ROLLED_BACK = ['cordon node-a', 'uncordon node-a']


def make_world(
        *pods: Pod, own_pod: str | None = None, **config: object) -> World:
    """One managed node with pods, and a server with free space."""
    world = World(own_pod=own_pod, **config)
    world.cluster.add_node(server(2000, 4 * GI, 10))
    world.cluster.add_node(managed('node-a'))
    world.cluster.add_pods(*(pods or [running('web', 'node-a')]))
    return world


# Selection


def test_unneeded_node_is_drained_and_removed_in_order() -> None:
    world = make_world()
    assert world.loop_until_unneeded()
    assert world.calls == REMOVED
    assert world.metric('pca_scale_down_total', result='success') == 1


def test_node_must_stay_unneeded_for_the_whole_time() -> None:
    world = make_world(unneeded_time=100)
    world.loop()
    world.loop(after=99)
    assert world.calls == []

    world.cluster.add_pods(
        running('busy', 'node-a', 1000))  # 55 %: the timer is reset
    world.loop(after=1)
    del world.cluster.pods['uid-busy']
    world.loop(after=1)
    world.loop(after=99)
    assert world.calls == []
    world.loop(after=1)
    assert world.calls == REMOVED


@pytest.mark.parametrize(
    'busy',
    [running('web', 'node-a', 1000), running('web', 'node-a', 0, 2 * GI)],
    ids=['cpu', 'memory'],
)
def test_node_at_the_threshold_is_kept(busy: Pod) -> None:
    world = make_world(busy, utilization_threshold=0.5)
    world.loop_until_unneeded()
    assert world.calls == []


@pytest.mark.parametrize(
    'node',
    [
        managed('node-a', unschedulable=True),  # cordoned by a user
        managed('node-a', ready=False),
        Node('node-a', Resources(2000, 4 * GI, 10)),  # no label
    ],
    ids=['cordoned', 'not-ready', 'no-label'],
)
def test_only_managed_ready_and_open_nodes_are_removed(node: Node) -> None:
    world = make_world()
    world.cluster.nodes['node-a'] = node
    world.loop_until_unneeded()
    assert world.calls == []


def test_labelled_node_without_an_instance_is_never_removed() -> None:
    world = make_world()
    world.cluster.instances = {
        'node-b': Instance('node-b', START),
        'node-c': Instance('x', START),
    }
    world.cluster.nodes['node-b'] = managed('node-b')
    world.cluster.add_pods(running('busy', 'node-b', 2000))
    world.loop_until_unneeded()
    assert not any(
        'node-a' in call
        for call in world.calls
    )


@pytest.mark.parametrize(
    'blocker',
    [
        running('x', 'node-a', owner_kind=None),
        running('x', 'node-a', local_storage=True),
        running('x', 'node-a', unsupported='node_selector'),
        running('x', 'node-a', namespace='kube-system'),
        running('autoscaler', 'node-a'),
    ],
    ids=[
        'no-controller',
        'local-storage',
        'unsupported',
        'kube-system',
        'own-pod',
    ],
)
def test_blocking_pods(blocker: Pod) -> None:
    world = make_world(blocker, own_pod='default/autoscaler')
    world.loop_until_unneeded()
    assert world.calls == []


def test_completed_daemon_set_and_mirror_pods_are_ignored() -> None:
    world = make_world(
        running('done', 'node-a', owner_kind=None, phase='Succeeded'),
        running('failed', 'node-a', 2000, owner_kind=None, phase='Failed'),
        running(
            'daemon',
            'node-a',
            1900,
            owner_kind='DaemonSet',
            namespace='kube-system',
        ),
        running(
            'mirror',
            'node-a',
            100,
            owner_kind='Node',
            mirror=True,
            local_storage=True,
        ),
    )
    world.loop_until_unneeded()
    assert world.calls == [
        'cordon node-a',
        'delete_instance node-a',
        'delete_node node-a',
    ]


@pytest.mark.parametrize('kind', ['DaemonSet', 'mirror'])
def test_daemon_set_and_mirror_pods_use_capacity_on_target_nodes(
        kind: str) -> None:
    extra = running('x', 'k3d-demo-server-0', 1950, owner_kind='DaemonSet')
    if kind == 'mirror':
        extra = replace(extra, owner_kind='Node', mirror=True)
    world = make_world(running('web', 'node-a', 100), extra)
    world.loop_until_unneeded()
    assert world.calls == []


def test_all_pods_must_fit_together() -> None:
    world = make_world(
        running('a', 'node-a', 400), running('b', 'node-a', 400))
    world.cluster.nodes['k3d-demo-server-0'] = server(700, 4 * GI, 10)
    world.loop_until_unneeded()
    assert world.calls == []


def test_unusable_target_nodes_do_not_count() -> None:
    world = make_world()
    open_server = world.cluster.nodes['k3d-demo-server-0']
    for target in (
        replace(open_server, ready=False),
        replace(open_server, unschedulable=True),
        replace(open_server, taints=(('dedicated', 'NoSchedule'),)),
    ):
        world.cluster.nodes['k3d-demo-server-0'] = target
        world.loop_until_unneeded()
    assert world.calls == []


def test_one_node_per_loop_and_cooldown_after_removal() -> None:
    world = make_world(scale_down_cooldown=60)
    world.cluster.add_node(managed('node-b'))
    world.loop_until_unneeded()
    assert world.calls == REMOVED
    world.loop(after=59)
    assert world.calls == REMOVED
    world.loop(after=1)
    assert world.calls[len(REMOVED) :] == [
        'cordon node-b',
        'delete_instance node-b',
        'delete_node node-b',
    ]


def test_min_is_respected_and_count_above_max_is_not_reduced_by_force() -> (
    None
):
    world = make_world(min_nodes=1)
    world.loop_until_unneeded()
    assert world.calls == []

    world = make_world(max_nodes=1, utilization_threshold=0)
    world.cluster.add_node(managed('node-b'))
    world.loop_until_unneeded()
    assert world.calls == []


def test_cooldown_after_process_start_and_after_scale_up() -> None:
    world = make_world(scale_down_cooldown=500, unneeded_time=0)
    world.loop(after=499)
    assert world.calls == []

    # Both existing nodes have less than 2000m free.
    world.cluster.add_pods(
        running('other', 'k3d-demo-server-0'), pending('big', 2000))
    world.loop()
    assert world.calls == ['create_instance']
    world.cluster.pods['uid-big'] = running('big', 'new-1', 2000)
    world.loop(after=499)
    assert len(world.calls) == 1
    world.loop(after=1)
    assert world.calls[1:] == REMOVED


def test_helpable_pending_pod_blocks_scale_down_but_others_do_not() -> None:
    world = make_world(running('web', 'node-a'), pending('waits', 100))
    world.loop_until_unneeded()
    assert world.calls == []

    del world.cluster.pods['uid-waits']
    world.cluster.add_pods(
        pending('big', 9000), pending('disk', unsupported='volume'))
    world.loop()
    assert world.calls == REMOVED


def test_no_removal_in_a_loop_that_scaled_up() -> None:
    # Without timers only the scale-up itself can hold the removal back.
    for_pods = make_world(unneeded_time=0, scale_down_cooldown=0)
    for_pods.cluster.add_pods(
        running('other', 'k3d-demo-server-0'), pending('big', 2000))
    for_pods.loop()
    assert for_pods.calls == ['create_instance']
    for_pods.cluster.pods['uid-big'] = running('big', 'new-1', 2000)
    for_pods.loop()
    assert for_pods.calls[1:] == REMOVED

    to_minimum = make_world(
        unneeded_time=0, scale_down_cooldown=0, min_nodes=2)
    to_minimum.loop()
    assert to_minimum.calls == ['create_instance']


def test_upcoming_node_blocks_scale_down() -> None:
    world = make_world()
    world.loop()
    world.cluster.instances['new-1'] = Instance('new-1', world.clock.now + 50)
    world.loop(after=100)
    assert world.calls == []


# Drain


def test_new_blocker_found_after_cordon_rolls_back() -> None:
    world = make_world()
    original = world.cluster.cordon

    def cordon(node_name: str) -> None:
        original(node_name)
        world.cluster.add_pods(running('late', 'node-a', owner_kind=None))

    world.cluster.cordon = cordon  # type: ignore[method-assign]
    world.loop_until_unneeded()
    assert world.calls == ROLLED_BACK


def test_refused_eviction_is_retried_with_backoff() -> None:
    world = make_world()
    world.cluster.refused_evictions = 3
    world.loop()
    world.clock.now += 100
    before = world.clock.now
    world.loop()
    assert world.calls == ['cordon node-a', *['evict web'] * 4, *REMOVED[2:]]
    assert world.clock.now - before == 1 + 2 + 4 + 8


def test_drain_timeout_rolls_back_and_starts_the_cooldown() -> None:
    world = make_world(
        drain_timeout=20, scale_down_cooldown=60, unneeded_time=0)
    world.cluster.refused_evictions = 1000
    world.loop(after=60)
    assert world.calls[0] == 'cordon node-a'
    assert set(world.calls[1:-1]) == {'evict web'}
    assert world.calls[-1] == 'uncordon node-a'
    assert not world.cluster.nodes['node-a'].unschedulable
    assert world.metric('pca_scale_down_total', result='failed') == 1

    world.cluster.calls.clear()
    world.cluster.refused_evictions = 0
    world.loop(after=59)
    assert world.calls == []
    world.loop(after=1)
    assert world.calls == REMOVED


def test_drain_waits_for_the_evicted_pod_to_disappear() -> None:
    world = make_world()

    def evict(pod: Pod) -> bool:
        world.cluster.calls.append(f'evict {pod.name}')
        world.cluster.pods[pod.uid] = replace(pod, terminating=True)
        return True

    world.cluster.evict = evict  # type: ignore[method-assign]
    world.loop_until_unneeded()
    assert world.calls == ['cordon node-a', 'evict web', 'uncordon node-a']


def test_api_error_during_eviction_rolls_back() -> None:
    world = make_world()  # a failed cordon has its own tests below
    world.cluster.errors['evict'] = KubeError('boom')
    world.loop_until_unneeded()
    assert world.calls == ['cordon node-a', 'evict web', 'uncordon node-a']
    assert not world.cluster.nodes['node-a'].unschedulable
    assert world.metric('pca_scale_down_total', result='failed') == 1


def test_node_that_cannot_be_drained_does_not_starve_others() -> None:
    world = make_world(unneeded_time=0, scale_down_cooldown=60)
    world.cluster.add_node(managed('node-b'))
    world.cluster.errors['evict'] = KubeError('boom')
    world.loop(after=60)
    assert world.calls == ['cordon node-a', 'evict web', 'uncordon node-a']
    world.loop(after=60)
    assert world.calls[3:] == [
        'cordon node-b',
        'delete_instance node-b',
        'delete_node node-b',
    ]


# Failures around the drain: resulting state, metric and cooldown


def on_cordon(world: World, change: Callable[[], object]) -> None:
    """Change the cluster right after the node was cordoned, once."""
    original = world.cluster.cordon
    pending_changes = [change]

    def cordon(node_name: str) -> None:
        original(node_name)
        while pending_changes:
            pending_changes.pop()()

    world.cluster.cordon = cordon  # type: ignore[method-assign]


def assert_reopened_with_cooldown(
        world: World, repair: Callable[[], object]) -> None:
    """The node is back in use, the next try is after the cooldown."""
    assert world.calls[-1] == 'uncordon node-a'
    assert not any(
        call.startswith('delete')
        for call in world.calls
    )
    assert 'node-a' in world.cluster.instances
    node = world.cluster.nodes['node-a']
    assert not node.unschedulable
    assert node.annotations == {}
    assert world.metric('pca_scale_down_total', result='failed') == 1
    assert world.metric('pca_scale_down_total', result='success') == 0

    repair()
    world.calls.clear()
    world.loop(after=59)
    assert world.calls == []
    world.loop(after=1)
    assert world.calls == REMOVED


@pytest.mark.parametrize(
    ('problem', 'message'),
    [
        ('pending', 'there are pending pods'),
        ('busy', 'the node is in use again'),
        ('not-ready', 'no longer managed and Ready'),
        ('label-removed', 'no longer managed and Ready'),
        ('blocker', 'has no controller'),
        ('new-instance', 'a node is still joining'),
        ('young-node-not-ready', 'a node is still joining'),
        ('minimum', 'not above the minimum'),
        ('list_nodes', 'boom'),
        ('list_pods', 'boom'),
        ('list_instances', 'boom'),
    ],
)
def test_failed_check_after_cordon(
        problem: str, message: str, caplog: pytest.LogCaptureFixture) -> None:
    min_nodes = 1 if problem == 'minimum' else 0
    world = make_world(
        unneeded_time=0, scale_down_cooldown=60, min_nodes=min_nodes)
    cluster = world.cluster
    if problem in ('young-node-not-ready', 'minimum'):
        cluster.add_node(managed('node-b'), age=0)
        cluster.add_pods(
            running('busy', 'node-b', 1500))  # so only node-a can be removed
    node_b = cluster.instances.get('node-b')
    late = {
        'pending': pending('late'),
        'busy': running('late', 'node-a', 1000),
        'blocker': running('late', 'node-a', owner_kind=None),
    }

    def change() -> None:
        if problem in late:
            cluster.add_pods(late[problem])
        elif problem == 'not-ready':
            cluster.nodes['node-a'] = replace(
                cluster.nodes['node-a'], ready=False)
        elif problem == 'label-removed':
            cluster.nodes['node-a'] = replace(
                cluster.nodes['node-a'], labels={})
        elif problem == 'new-instance':
            cluster.instances['new-9'] = Instance('new-9', world.clock.now)
        elif problem == 'young-node-not-ready':
            cluster.nodes['node-b'] = replace(
                cluster.nodes['node-b'], ready=False)
        elif problem == 'minimum':
            del cluster.instances['node-b']
        elif problem == 'list_instances':
            cluster.errors[problem] = ProviderError('boom')
        else:
            cluster.errors[problem] = KubeError('boom')

    def repair() -> None:
        cluster.pods.pop('uid-late', None)
        cluster.errors.clear()
        cluster.nodes['node-a'] = managed('node-a')
        cluster.instances.pop('new-9', None)
        if node_b:
            cluster.nodes['node-b'] = managed('node-b')
            cluster.instances['node-b'] = node_b

    on_cordon(world, change)
    assert world.loop(after=60)
    assert world.calls == ROLLED_BACK  # nothing was evicted
    assert message in caplog.text
    assert_reopened_with_cooldown(world, repair)


def test_unexpected_pod_during_drain_is_not_evicted() -> None:
    world = make_world(unneeded_time=0, scale_down_cooldown=60)
    original = world.cluster.evict

    def evict(pod: Pod) -> bool:
        world.cluster.add_pods(running('stranger', 'node-a'))
        return original(pod)

    world.cluster.evict = evict  # type: ignore[method-assign]
    assert world.loop(after=60)
    assert world.calls == ['cordon node-a', 'evict web', 'uncordon node-a']
    assert 'uid-stranger' in world.cluster.pods

    def repair() -> None:
        world.cluster.evict = original  # type: ignore[method-assign]
        world.cluster.pods.clear()
        world.cluster.add_pods(running('web', 'node-a'))

    assert_reopened_with_cooldown(world, repair)


def test_failed_node_object_deletion_is_finished_by_leftover_cleanup() -> None:
    world = make_world(unneeded_time=0, scale_down_cooldown=60)
    world.cluster.add_node(managed('node-b'))
    world.cluster.errors['delete_node'] = KubeError('boom')
    assert not world.loop(after=60)
    assert world.calls == REMOVED  # the last call failed
    assert 'node-a' not in world.cluster.instances
    # The dead node stays closed: it still looks Ready, but must not get
    # pods.
    assert world.cluster.nodes['node-a'].cordoned_by_autoscaler
    assert world.cluster.nodes['node-a'].unschedulable
    assert world.metric('pca_scale_down_total', result='success') == 1
    assert world.metric('pca_scale_down_total', result='failed') == 0
    assert world.metric('pca_loop_errors_total') == 1

    world.cluster.errors.clear()
    world.calls.clear()
    world.cluster.nodes['node-a'] = replace(
        world.cluster.nodes['node-a'], ready=False)
    assert world.loop(after=59)
    assert world.calls == [
        'delete_node node-a'
    ]  # node-b waits for the cooldown
    world.loop(after=1)
    assert world.calls[1:] == [
        'cordon node-b',
        'delete_instance node-b',
        'delete_node node-b',
    ]


def test_failed_uncordon_is_repeated_by_the_next_loop() -> None:
    world = make_world(unneeded_time=0, scale_down_cooldown=60)
    world.cluster.errors |= {
        'evict': KubeError('boom'),
        'uncordon': KubeError('boom'),
    }
    assert not world.loop(after=60)
    assert world.calls == ['cordon node-a', 'evict web', 'uncordon node-a']
    assert 'node-a' in world.cluster.instances
    assert world.cluster.nodes['node-a'].cordoned_by_autoscaler
    assert world.metric('pca_scale_down_total', result='failed') == 1
    assert world.metric('pca_loop_errors_total') == 1

    world.cluster.errors.clear()
    world.calls.clear()
    assert world.loop(after=30)
    assert world.calls == ['uncordon node-a']
    assert not world.cluster.nodes['node-a'].unschedulable
    assert world.metric('pca_scale_down_total', result='failed') == 2
    world.loop(after=59)  # recovery started the cooldown again
    assert world.calls == ['uncordon node-a']
    world.loop(after=1)
    assert world.calls[1:] == REMOVED


def failing_cordon(
        world: World, *, applied: bool, by_user: bool = False) -> None:
    """The request fails, but the node may be cordoned anyway.

    The request may have been applied, or a user did it.
    """
    original = world.cluster.cordon

    def cordon(node_name: str) -> None:
        if applied:
            original(node_name)
        else:
            world.calls.append(f'cordon {node_name}')
        if by_user:
            node = world.cluster.nodes[node_name]
            world.cluster.nodes[node_name] = replace(node, unschedulable=True)
        world.cluster.cordon = original  # type: ignore[method-assign]
        raise KubeError('connection lost')

    world.cluster.cordon = cordon  # type: ignore[method-assign]


def test_failed_cordon_does_not_undo_a_cordon_by_a_user() -> None:
    world = make_world(unneeded_time=0, scale_down_cooldown=60)
    failing_cordon(world, applied=False, by_user=True)
    assert world.loop(after=60)
    assert world.calls == ['cordon node-a']
    assert world.cluster.nodes['node-a'].unschedulable
    assert world.metric('pca_scale_down_total', result='failed') == 1


def test_failed_cordon_that_was_not_applied_needs_no_rollback() -> None:
    world = make_world(unneeded_time=0, scale_down_cooldown=60)
    failing_cordon(world, applied=False)
    assert world.loop(after=60)
    assert world.calls == ['cordon node-a']
    assert not world.cluster.nodes['node-a'].unschedulable
    assert world.metric('pca_scale_down_total', result='failed') == 1
    world.loop(after=59)
    assert world.calls == ['cordon node-a']
    world.loop(after=1)
    assert world.calls[1:] == REMOVED


def test_failed_cordon_that_was_applied_is_rolled_back() -> None:
    world = make_world(unneeded_time=0, scale_down_cooldown=60)
    failing_cordon(world, applied=True)
    assert world.loop(after=60)
    assert world.calls == ROLLED_BACK
    assert_reopened_with_cooldown(world, repair=lambda: None)


def test_failed_cordon_and_failed_reread_are_left_for_recovery() -> None:
    world = make_world(unneeded_time=0, scale_down_cooldown=60)
    failing_cordon(world, applied=True)
    failed_cordon = world.cluster.cordon

    def cordon(node_name: str) -> None:
        world.cluster.errors['list_nodes'] = KubeError('boom')
        failed_cordon(node_name)

    world.cluster.cordon = cordon  # type: ignore[method-assign]
    assert not world.loop(after=60)
    assert world.calls == ['cordon node-a']
    assert world.cluster.nodes['node-a'].cordoned_by_autoscaler
    assert world.metric('pca_scale_down_total', result='failed') == 1

    world.cluster.errors.clear()
    assert world.loop(after=1)
    assert world.calls == ROLLED_BACK
    assert not world.cluster.nodes['node-a'].unschedulable


# Deletion and recovery


def test_instance_still_present_after_deletion_reopens_the_node() -> None:
    world = make_world()
    world.cluster.errors['delete_instance'] = ProviderError('still exists')
    world.loop_until_unneeded()
    assert world.calls == [*REMOVED[:3], 'uncordon node-a']
    assert world.metric('pca_scale_down_total', result='failed') == 1
    world.loop(after=59)
    assert len(world.calls) == 4  # cooldown


@pytest.mark.parametrize('instance_exists', [True, False])
def test_unconfirmed_deletion_is_resolved_by_the_next_loop(
        instance_exists: bool) -> None:
    world = make_world()
    world.cluster.errors['delete_instance'] = DeletionUnconfirmedError(
        'list failed')
    world.loop_until_unneeded()
    assert world.calls == REMOVED[:3]  # nothing else is changed

    if instance_exists:
        world.loop()
        assert world.calls[3:] == ['uncordon node-a']
        return
    del world.cluster.instances['node-a']
    world.loop()
    assert (
        world.calls == REMOVED[:3]
    )  # still Ready, so the node stays cordoned
    world.cluster.nodes['node-a'] = replace(
        world.cluster.nodes['node-a'], ready=False)
    world.loop()
    assert world.calls == REMOVED


def cordoned(by_autoscaler: bool) -> Node:
    mark = {CORDON_ANNOTATION: 'true'} if by_autoscaler else {}
    return managed('node-a', unschedulable=True, annotations=mark)


def test_recovery_after_restart() -> None:
    world = make_world(unneeded_time=0)
    world.cluster.nodes['node-a'] = cordoned(by_autoscaler=True)
    world.loop(after=60)
    assert world.calls == ['uncordon node-a']
    assert world.metric('pca_scale_down_total', result='failed') == 1
    world.loop(after=59)
    assert len(world.calls) == 1  # the cooldown was started


def test_mark_left_after_a_manual_uncordon_is_removed() -> None:
    world = make_world()
    world.cluster.nodes['node-a'] = replace(
        cordoned(by_autoscaler=True), unschedulable=False)
    world.loop()
    assert world.cluster.nodes['node-a'].annotations == {}
    # Otherwise this cordon, made by a user, would be undone.
    world.cluster.nodes['node-a'] = replace(
        world.cluster.nodes['node-a'], unschedulable=True)
    world.loop()
    assert world.cluster.nodes['node-a'].unschedulable


def test_recovery_does_not_touch_user_cordons_or_dead_nodes() -> None:
    world = make_world()
    world.cluster.nodes['node-a'] = cordoned(by_autoscaler=False)
    world.loop()
    world.cluster.nodes['node-a'] = cordoned(by_autoscaler=True)
    del world.cluster.instances['node-a']
    world.loop()
    world.cluster.errors['list_instances'] = ProviderError('boom')
    world.loop()
    assert world.calls == []


def test_only_leftover_nodes_are_cleaned_up() -> None:
    world = make_world()
    world.cluster.add_node(
        managed('node-stopped', ready=False))  # the instance is listed
    for node in (
        managed('node-gone', ready=False),
        managed('node-alive'),
        managed('foreign', ready=False),
        Node('node-unlabelled', Resources(), ready=False),
    ):
        world.cluster.nodes[node.name] = node
    world.loop()
    assert world.calls == ['delete_node node-gone']


# Dry-run


def test_dry_run_changes_nothing(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level('INFO')

    def dry_world() -> World:
        world = make_world(
            dry_run=True, unneeded_time=0, scale_down_cooldown=0)
        for method in (
            'cordon',
            'uncordon',
            'evict',
            'delete_node',
            'create_instance',
        ):
            world.cluster.errors[method] = AssertionError(
                'mutation in dry-run')
        world.cluster.errors['delete_instance'] = AssertionError(
            'mutation in dry-run')
        return world

    scale_down = dry_world()
    scale_up = dry_world()
    scale_up.cluster.add_pods(
        pending('big', 2000), pending('big2', 2000), pending('big3', 2000))
    to_min = dry_world()
    to_min.config = replace(to_min.config, min_nodes=2)
    to_min.restart()
    cleanup = dry_world()
    cleanup.cluster.nodes['node-a'] = cordoned(by_autoscaler=True)
    cleanup.cluster.nodes['node-gone'] = managed('node-gone', ready=False)
    cleanup.cluster.instances['node-lost'] = Instance(
        'node-lost', START - 1000)

    for world, messages in (
        (scale_down, ['remove node node-a']),
        (scale_up, ['add 2 node(s)']),
        (to_min, ['add 1 node(s)']),
        (
            cleanup,
            [
                'uncordon node node-a',
                'delete leftover node node-gone',
                'delete instance node-lost that never joined',
            ],
        ),
    ):
        caplog.clear()
        assert world.loop()
        assert world.calls == []
        for message in messages:
            assert f'[dry-run] would {message}' in caplog.text
