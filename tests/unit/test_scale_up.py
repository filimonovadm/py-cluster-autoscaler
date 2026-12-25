import pytest
from unit.helpers import START, World, managed, pending, running

from py_cluster_autoscaler.interfaces import Instance, KubeError, ProviderError
from py_cluster_autoscaler.model import Pod


def full_node_pods(count: int) -> list[Pod]:
    """Pending pods that need one whole new node each."""
    return [pending(f'p{i}', 2000) for i in range(count)]


def test_adds_the_calculated_number_of_nodes() -> None:
    world = World()
    world.cluster.add_pods(*full_node_pods(2))
    assert world.loop()
    assert world.calls == ['create_instance'] * 2
    assert world.metric('pca_scale_up_total', result='success') == 2


def test_oversized_and_unsupported_pods_do_not_add_nodes_but_are_reported(
        caplog: pytest.LogCaptureFixture) -> None:
    world = World()
    world.cluster.add_pods(
        pending('big', 9000), pending('disk', unsupported='volume'))
    world.loop()
    assert world.calls == []
    assert world.metric('pca_candidate_pods') == 2
    assert world.metric('pca_ignored_pods', reason='too_large') == 1
    assert world.metric('pca_ignored_pods', reason='volume') == 1
    assert 'cannot help pod default/big: too_large' in caplog.text
    assert 'cannot help pod default/disk: volume' in caplog.text

    world.cluster.add_pods(pending('ok'))
    world.loop()
    assert world.calls == ['create_instance']


def test_reason_disappears_from_metrics_with_the_pod() -> None:
    world = World()
    world.cluster.add_pods(pending('big', 9000))
    world.loop()
    world.cluster.pods.clear()
    world.loop()
    assert world.metric('pca_ignored_pods', reason='too_large') is None


def test_repeated_loops_wait_for_nodes_that_are_still_joining() -> None:
    world = World(scale_up_cooldown=0)
    world.cluster.join_immediately = False
    world.cluster.add_pods(*full_node_pods(2))
    for _ in range(5):
        world.loop(after=10)
    assert world.calls == ['create_instance'] * 2
    assert world.metric('pca_upcoming_nodes') == 2

    # The same holds while the nodes are Ready but still have the
    # joining taint.
    taint = (('node.kubernetes.io/not-ready', 'NoSchedule'),)
    for name in ('new-1', 'new-2'):
        world.cluster.nodes[name] = managed(name, taints=taint)
    world.loop(after=10)
    # And after a restart, because the age comes from the provider.
    world.restart()
    world.loop(after=10)
    assert len(world.calls) == 2


def test_instance_that_never_joins_is_replaced() -> None:
    world = World(provisioning_timeout=100)
    world.cluster.join_immediately = False
    world.cluster.add_pods(*full_node_pods(1))
    world.loop()
    world.loop(after=99)
    assert world.calls == ['create_instance']
    world.loop(after=1)
    assert world.calls == [
        'create_instance',
        'delete_instance new-1',
        'create_instance',
    ]


def test_expired_instance_that_cannot_be_deleted_counts_towards_max() -> None:
    world = World(max_nodes=1)
    world.cluster.instances['node-a'] = Instance('node-a', START - 1000)
    world.cluster.errors['delete_instance'] = ProviderError('boom')
    world.cluster.add_pods(*full_node_pods(1))
    assert world.loop()
    assert world.calls == ['delete_instance node-a']
    assert world.metric('pca_managed_nodes') == 1
    assert world.metric('pca_upcoming_nodes') == 0


def test_expired_instance_with_a_not_ready_node_gives_no_capacity() -> None:
    world = World(max_nodes=2)
    world.cluster.add_node(managed('node-a', ready=False))
    world.cluster.add_pods(*full_node_pods(2))
    world.loop()
    assert world.calls == ['create_instance']


def test_failed_create_starts_the_cooldown_and_does_not_stop_the_loop() -> (
    None
):
    world = World(scale_up_cooldown=30, min_nodes=1)
    world.cluster.errors['create_instance'] = ProviderError('boom')
    world.cluster.add_pods(*full_node_pods(3))
    assert world.loop()
    assert world.loop(after=29)
    assert world.calls == [
        'create_instance'
    ]  # one attempt, even though count < min
    assert world.metric('pca_scale_up_total', result='failed') == 1

    world.cluster.errors.clear()
    world.loop(after=1)
    assert world.calls == ['create_instance'] * 4


def test_max_is_never_exceeded() -> None:
    world = World(max_nodes=3, scale_up_cooldown=0)
    world.cluster.add_node(managed('node-a'))
    world.cluster.add_pods(running('busy', 'node-a', 2000), *full_node_pods(5))
    for _ in range(3):
        world.loop(after=1)
    assert world.calls == ['create_instance'] * 2
    assert len(world.cluster.instances) == 3


def test_count_is_raised_to_min_despite_cooldown() -> None:
    world = World(min_nodes=2, scale_up_cooldown=1000)
    world.loop()
    assert world.calls == ['create_instance'] * 2
    del world.cluster.instances['new-1'], world.cluster.nodes['new-1']
    world.loop(after=1)
    assert world.calls == ['create_instance'] * 3


def test_scale_up_cooldown() -> None:
    world = World(scale_up_cooldown=30)
    world.cluster.add_pods(pending('a', 2000))
    world.loop()
    world.cluster.pods.clear()
    world.cluster.add_pods(running('a', 'new-1', 2000), pending('b', 2000))
    world.loop(after=29)
    assert world.calls == ['create_instance']
    world.loop(after=1)
    assert world.calls == ['create_instance'] * 2


@pytest.mark.parametrize(
    ('method', 'error'),
    [
        ('list_instances', ProviderError('boom')),
        ('list_nodes', KubeError('boom')),
        ('list_pods', KubeError('boom')),
        ('list_nodes', ValueError('a bug')),
    ],
)
def test_failed_listing_changes_nothing_and_the_next_loop_works(
        method: str, error: Exception) -> None:
    world = World(min_nodes=1)
    world.cluster.add_pods(pending('a'))
    world.cluster.errors[method] = error
    assert not world.loop()
    assert world.calls == []
    assert world.metric('pca_loop_errors_total') == 1
    assert world.metric('pca_last_successful_loop_timestamp_seconds') == 0

    world.cluster.errors.clear()
    assert world.loop(after=5)
    assert world.calls == ['create_instance']
    assert (
        world.metric('pca_last_successful_loop_timestamp_seconds') == START + 5
    )
    assert world.metric('pca_loop_duration_seconds_count') == 2


def test_metrics_show_limits_and_zero_counters_from_the_start() -> None:
    world = World(min_nodes=1, max_nodes=4)
    assert world.metric('pca_min_nodes') == 1
    assert world.metric('pca_max_nodes') == 4
    for direction in ('up', 'down'):
        for result in ('success', 'failed'):
            assert (
                world.metric(f'pca_scale_{direction}_total', result=result)
                == 0
            )
