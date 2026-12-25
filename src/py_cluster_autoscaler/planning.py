"""Scaling decisions as pure functions:

no API calls, no clock, no state.
"""

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass

from py_cluster_autoscaler.interfaces import Instance
from py_cluster_autoscaler.model import Node, Pod, Resources, total


@dataclass(frozen=True)
class ScaleUpPlan:
    nodes_to_add: int
    helpable: tuple[Pod, ...]  # pods that a new node could run
    ignored: tuple[
        tuple[Pod, str], ...
    ]  # pods that a new node cannot help, with the reason


def used_on(node_name: str, pods: Iterable[Pod]) -> Resources:
    """Sum requests on a node.

    Terminating pods still count until they are really gone.
    """
    return total(
        p.request for p in pods if p.node_name == node_name and not p.completed
    )


def free_on(node: Node, pods: Iterable[Pod]) -> Resources:
    return node.allocatable - used_on(node.name, pods)


def new_node_capacity(
        template: Resources,
        managed_nodes: Iterable[Node],
        pods: Iterable[Pod],
) -> Resources:
    """Capacity that a new node offers to ordinary pods.

    The template may promise more than real nodes have, so the smaller
    value wins. One pod of every DaemonSet will also run there.
    """
    capacity = template
    for node in managed_nodes:
        if node.ready:
            capacity = capacity.minimum(node.allocatable)
    daemon_sets: dict[str, Resources] = {}
    for pod in pods:
        if (
            pod.owner_kind == 'DaemonSet'
            and pod.owner_uid
            and not pod.completed
        ):
            known = daemon_sets.get(pod.owner_uid, Resources())
            daemon_sets[pod.owner_uid] = known.maximum(pod.request)
    return capacity - total(daemon_sets.values())


def upcoming_instances(
        instances: Iterable[Instance],
        nodes: Iterable[Node],
        now: float,
        provisioning_timeout: float,
) -> list[Instance]:
    """Instances that are still expected to become usable nodes."""
    joined = {
        node.name
        for node in nodes
        if node.joined
    }
    return [
        instance
        for instance in instances
        if instance.name not in joined
        and now - instance.created < provisioning_timeout
    ]


def plan_scale_up(
        pods: Sequence[Pod],
        nodes: Iterable[Node],
        upcoming: Collection[Instance],
        new_node: Resources,
) -> ScaleUpPlan:
    """Calculate how many nodes to add for the pending pods."""
    helpable: list[Pod] = []
    ignored: list[tuple[Pod, str]] = []
    # Free space comes first, then nodes on their way, and only then new
    # nodes.
    bins = [
        free_on(node, pods)
        for node in nodes
        if node.accepts_pods
    ]
    bins += [new_node] * len(upcoming)
    known_bins = len(bins)

    for pod in _largest_first((
        p
        for p in pods
        if p.is_candidate
    ), new_node):
        if pod.unsupported:
            ignored.append((pod, pod.unsupported))
            continue
        fits_new_node = pod.request.fits_in(new_node)
        if fits_new_node:
            helpable.append(pod)
        if _place(pod, bins):
            continue
        if fits_new_node:
            bins.append(new_node - pod.request)
        else:
            ignored.append((pod, 'too_large'))
    return ScaleUpPlan(len(bins) - known_bins, tuple(helpable), tuple(ignored))


def utilization(node: Node, pods: Iterable[Pod]) -> float:
    """Share of the node reserved by its own workload:

    the larger of CPU and memory.
    """
    used = total(
        p.request
        for p in pods
        if p.node_name == node.name and not p.completed and not p.tied_to_node
    )
    return _largest_share(used, node.allocatable)


def pods_to_move(node_name: str, pods: Iterable[Pod]) -> list[Pod]:
    return [
        p
        for p in pods
        if p.node_name == node_name and not p.completed and not p.tied_to_node
    ]


def removal_blocker(
        node: Node,
        nodes: Iterable[Node],
        pods: Sequence[Pod],
        own_pod: str | None,
) -> str | None:
    """Return why the pods cannot move to other nodes.

    None means that they can.
    """
    moving = pods_to_move(node.name, pods)
    for pod in moving:
        if reason := _pod_blocker(pod, own_pod):
            return f'pod {pod.full_name}: {reason}'

    bins = [
        free_on(n, pods)
        for n in nodes
        if n.accepts_pods and n.name != node.name
    ]
    for pod in _largest_first(moving, node.allocatable):
        if not _place(pod, bins):
            return f'pod {pod.full_name}: does not fit on other nodes'
    return None


def _pod_blocker(pod: Pod, own_pod: str | None) -> str | None:
    if pod.full_name == own_pod:
        return 'is the autoscaler itself'
    if pod.namespace == 'kube-system':
        return 'is a system pod'
    if pod.owner_kind is None:
        return 'has no controller to recreate it'
    if pod.local_storage:
        return 'uses emptyDir or hostPath'
    if pod.unsupported:
        return f'uses an unsupported feature ({pod.unsupported})'
    return None


def _place(pod: Pod, bins: list[Resources]) -> bool:
    """Put the pod into the first bin with enough space."""
    for index, free in enumerate(bins):
        if pod.request.fits_in(free):
            bins[index] = free - pod.request
            return True
    return False


def _largest_first(pods: Iterable[Pod], node_size: Resources) -> list[Pod]:
    return sorted(
        pods,
        key=lambda p: (-_largest_share(p.request, node_size), p.full_name),
    )


def _largest_share(request: Resources, capacity: Resources) -> float:
    return max(
        need / have if have > 0 else float(need > 0)
        for need, have in (
            (request.cpu, capacity.cpu),
            (request.memory, capacity.memory),
        )
    )
