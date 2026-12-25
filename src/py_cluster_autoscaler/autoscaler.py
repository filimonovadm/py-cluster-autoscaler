"""The control loop: observe, clean up, scale up, or scale down."""

import logging
import time
from collections.abc import Callable, Sequence

from py_cluster_autoscaler.config import Config
from py_cluster_autoscaler.drain import DrainError, drain
from py_cluster_autoscaler.interfaces import (
    DeletionUnconfirmedError,
    Instance,
    KubeApi,
    KubeError,
    NodeProvider,
    ProviderError,
)
from py_cluster_autoscaler.metrics import Metrics
from py_cluster_autoscaler.model import Node, Pod, Resources
from py_cluster_autoscaler.planning import (
    ScaleUpPlan,
    new_node_capacity,
    plan_scale_up,
    pods_to_move,
    removal_blocker,
    upcoming_instances,
    utilization,
)

log = logging.getLogger(__name__)


class Autoscaler:
    def __init__(
            self,
            config: Config,
            kube: KubeApi,
            provider: NodeProvider,
            metrics: Metrics,
            own_pod: str | None = None,
            clock: Callable[[], float] = time.time,
            sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._config = config
        self._kube = kube
        self._provider = provider
        self._metrics = metrics
        self._own_pod = own_pod
        self._clock = clock
        self._sleep = sleep
        self._scale_up_after = 0.0
        self._last_create_failed = False
        self._scale_down_after = clock() + config.scale_down_cooldown
        self._unneeded_since: dict[str, float] = {}
        metrics.min_nodes.set(config.min_nodes)
        metrics.max_nodes.set(config.max_nodes)

    def run_once(self) -> bool:
        """Run one loop.

        Errors are logged and counted; the next loop starts from fresh
        data.
        """
        with self._metrics.loop_duration.time():
            try:
                self._loop()
            except (KubeError, ProviderError) as error:
                log.error('Loop failed: %s', error)
            except Exception:
                log.exception('Loop failed unexpectedly')
            else:
                self._metrics.last_success.set(self._clock())
                return True
        self._metrics.loop_errors.inc()
        return False

    def _loop(self) -> None:
        instances = self._provider.list_instances()
        nodes = self._kube.list_nodes()
        if self._recover_cordons(nodes, instances):
            nodes = self._kube.list_nodes()
        self._delete_leftover_nodes(nodes, instances)
        instances = self._delete_unregistered(nodes, instances)
        pods = self._kube.list_pods()

        upcoming = upcoming_instances(
            instances, nodes, self._clock(), self._config.provisioning_timeout)
        plan = plan_scale_up(
            pods,
            nodes,
            upcoming,
            self._new_node_capacity(nodes, instances, pods),
        )
        self._report(instances, upcoming, pods, plan)

        scaled_up = self._scale_up(len(instances), plan)
        candidates = self._unneeded_nodes(nodes, instances, pods)
        if not (scaled_up or upcoming or plan.helpable):
            self._scale_down(candidates, len(instances), nodes, pods)

    # Observation

    def _new_node_capacity(
            self,
            nodes: Sequence[Node],
            instances: Sequence[Instance],
            pods: Sequence[Pod],
    ) -> Resources:
        managed = _managed_nodes(nodes, instances)
        return new_node_capacity(self._config.node_template, managed, pods)

    def _report(
            self,
            instances: Sequence[Instance],
            upcoming: Sequence[Instance],
            pods: Sequence[Pod],
            plan: ScaleUpPlan,
    ) -> None:
        self._metrics.managed_nodes.set(len(instances))
        self._metrics.upcoming_nodes.set(len(upcoming))
        self._metrics.candidate_pods.set(sum(
            pod.is_candidate
            for pod in pods
        ))
        self._metrics.ignored_pods.clear()
        for pod, reason in plan.ignored:
            self._metrics.ignored_pods.labels(reason).inc()
            log.warning(
                'A new node cannot help pod %s: %s', pod.full_name, reason)

    # Cleanup after earlier failures

    def _recover_cordons(
            self,
            nodes: Sequence[Node],
            instances: Sequence[Instance],
    ) -> bool:
        """Reopen nodes left cordoned by an unfinished removal.

        This happens, for example, after a crash. If the instance is
        gone, the node stays cordoned until it is deleted as a leftover.
        """
        recovered = False
        for node in _managed_nodes(nodes, instances):
            if not node.cordoned_by_autoscaler or self._dry_run(
                f'uncordon node {node.name}'):
                continue
            log.warning(
                'Uncordoning node %s after an unfinished removal', node.name)
            self._removal_failed()
            self._kube.uncordon(node.name)
            recovered = True
        return recovered

    def _delete_leftover_nodes(
            self,
            nodes: Sequence[Node],
            instances: Sequence[Instance],
    ) -> None:
        """Delete Node objects whose instance no longer exists."""
        existing = {
            instance.name
            for instance in instances
        }
        for node in nodes:
            leftover = (
                node.has_managed_label
                and not node.ready
                and node.name not in existing
                and self._provider.owns_name(node.name)
            )
            if leftover and not self._dry_run(
                f'delete leftover node {node.name}'):
                log.info('Deleting leftover node %s', node.name)
                self._kube.delete_node(node.name)

    def _delete_unregistered(
            self,
            nodes: Sequence[Node],
            instances: Sequence[Instance],
    ) -> list[Instance]:
        """Delete instances that never became Kubernetes nodes.

        Return the remaining ones.
        """
        registered = {
            node.name
            for node in nodes
        }
        remaining = list(instances)
        for instance in instances:
            age = self._clock() - instance.created
            if (
                instance.name in registered
                or age < self._config.provisioning_timeout
            ):
                continue
            if self._dry_run(
                f'delete instance {instance.name} that never joined'):
                continue
            log.warning(
                'Instance %s did not join in time, deleting it', instance.name)
            try:
                self._provider.delete_instance(instance.name)
            except ProviderError as error:
                log.error(
                    'Cannot delete instance %s: %s', instance.name, error)
                self._removal_failed()
            else:
                remaining.remove(instance)
                self._removal_succeeded()
        return remaining

    # Scale-up

    def _scale_up(self, count: int, plan: ScaleUpPlan) -> bool:
        """Create nodes.

        Return True if a scale-up was needed and allowed.
        """
        cooling_down = self._clock() < self._scale_up_after
        to_minimum = max(self._config.min_nodes - count, 0)
        if cooling_down and self._last_create_failed:
            to_minimum = 0
        for_pods = 0 if cooling_down else plan.nodes_to_add
        wanted = max(to_minimum, for_pods)
        allowed = min(wanted, max(self._config.max_nodes - count, 0))
        if plan.nodes_to_add:
            log.info(
                'Pending pods need %d more node(s), adding %d '
                '(now %d, max %d%s)',
                plan.nodes_to_add,
                allowed,
                count,
                self._config.max_nodes,
                ', cooldown is active' if cooling_down else '',
            )
        if not allowed:
            return False
        if self._dry_run(f'add {allowed} node(s)'):
            return True

        for _ in range(allowed):
            if not self._create_node():
                break
        self._scale_up_after = self._clock() + self._config.scale_up_cooldown
        self._start_scale_down_cooldown()
        return True

    def _create_node(self) -> bool:
        try:
            name = self._provider.create_instance()
        except ProviderError as error:
            log.error('Cannot create a node: %s', error)
            self._metrics.scale_up.labels('failed').inc()
            self._last_create_failed = True
            return False
        log.info('Created node %s', name)
        self._metrics.scale_up.labels('success').inc()
        self._last_create_failed = False
        return True

    # Scale-down

    def _unneeded_nodes(
            self,
            nodes: Sequence[Node],
            instances: Sequence[Instance],
            pods: Sequence[Pod],
    ) -> list[Node]:
        """Track nodes with low utilisation.

        Return those that had it for long enough.
        """
        now = self._clock()
        low = [
            node
            for node in _managed_nodes(nodes, instances)
            if node.ready
            and not node.unschedulable
            and utilization(node, pods) < self._config.utilization_threshold
        ]
        self._unneeded_since = {
            node.name: self._unneeded_since.get(node.name, now) for node in low
        }
        # The longest unneeded goes first. A failed removal resets the
        # timer of its node, so one node that cannot be drained does not
        # keep others from being removed.
        low.sort(key=lambda node: self._unneeded_since[node.name])
        return [
            node
            for node in low
            if now - self._unneeded_since[node.name]
            >= self._config.unneeded_time
        ]

    def _scale_down(
            self,
            candidates: Sequence[Node],
            count: int,
            nodes: Sequence[Node],
            pods: Sequence[Pod],
    ) -> None:
        """Remove at most one node."""
        if (
            count <= self._config.min_nodes
            or self._clock() < self._scale_down_after
        ):
            return
        for node in candidates:
            if blocker := removal_blocker(node, nodes, pods, self._own_pod):
                log.info('Keeping unneeded node %s: %s', node.name, blocker)
                continue
            if not self._dry_run(f'remove node {node.name}'):
                self._remove_node(node.name)
            return

    def _remove_node(self, name: str) -> None:
        """Drain and delete a node.

        This always finishes or rolls back within one loop.
        """
        log.info('Removing node %s', name)
        cordoned = False
        try:
            self._kube.cordon(name)
            cordoned = True
            drain(
                self._kube,
                name,
                self._check_again(name),
                self._config.drain_timeout,
                self._clock,
                self._sleep,
            )
            self._provider.delete_instance(name)
        except DeletionUnconfirmedError as error:
            # The instance may be gone, so do not reopen the node. The
            # next loop will know.
            log.error('Removal of %s is unconfirmed: %s', name, error)
            self._removal_failed(name)
            return
        except Exception as error:
            log.error('Cannot remove node %s, rolling back: %s', name, error)
            self._removal_failed(name)
            # A failed cordon request may still have been applied.
            # Without our mark, the node is either open or cordoned by a
            # user. If this check fails, the next loop recovers.
            if cordoned or self._has_cordon_mark(name):
                self._kube.uncordon(name)
            if not isinstance(error, (KubeError, ProviderError, DrainError)):
                raise
            return
        self._removal_succeeded(name)
        self._kube.delete_node(name)
        log.info('Removed node %s', name)

    def _has_cordon_mark(self, name: str) -> bool:
        return any(
            n.name == name and n.cordoned_by_autoscaler
            for n in self._kube.list_nodes()
        )

    def _check_again(self, name: str) -> list[Pod]:
        """Repeat the checks on fresh data.

        No new pods can arrive on the node now.
        """
        instances = self._provider.list_instances()
        nodes, pods = self._kube.list_nodes(), self._kube.list_pods()
        node = next(
            (
                n
                for n in _managed_nodes(nodes, instances)
                if n.name == name
            ),
            None,
        )
        if node is None or not node.ready:
            raise DrainError('the node is no longer managed and Ready')
        if len(instances) <= self._config.min_nodes:
            raise DrainError('the number of nodes is not above the minimum')
        if upcoming_instances(
            instances,
            nodes,
            self._clock(),
            self._config.provisioning_timeout,
        ):
            raise DrainError('a node is still joining')
        if utilization(node, pods) >= self._config.utilization_threshold:
            raise DrainError('the node is in use again')
        if blocker := removal_blocker(node, nodes, pods, self._own_pod):
            raise DrainError(blocker)
        capacity = self._new_node_capacity(nodes, instances, pods)
        if plan_scale_up(pods, nodes, (), capacity).helpable:
            raise DrainError('there are pending pods')
        return pods_to_move(name, pods)

    def _removal_succeeded(self, name: str = '') -> None:
        self._metrics.scale_down.labels('success').inc()
        self._unneeded_since.pop(name, None)
        self._start_scale_down_cooldown()

    def _removal_failed(self, name: str = '') -> None:
        self._metrics.scale_down.labels('failed').inc()
        self._unneeded_since.pop(name, None)
        self._start_scale_down_cooldown()

    def _start_scale_down_cooldown(self) -> None:
        self._scale_down_after = (
            self._clock() + self._config.scale_down_cooldown
        )

    def _dry_run(self, action: str) -> bool:
        """In dry-run mode, log the action and return True."""
        if self._config.dry_run:
            log.info('[dry-run] would %s', action)
        return self._config.dry_run


def _managed_nodes(
        nodes: Sequence[Node], instances: Sequence[Instance]) -> list[Node]:
    """A node is managed if it has the label and an instance.

    Both must have the same name.
    """
    names = {
        instance.name
        for instance in instances
    }
    return [
        node for node in nodes if node.has_managed_label and node.name in names
    ]
