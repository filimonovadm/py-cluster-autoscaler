"""Moving pods away from a cordoned node."""

import logging
from collections.abc import Callable, Collection

from py_cluster_autoscaler.interfaces import KubeApi
from py_cluster_autoscaler.model import Pod
from py_cluster_autoscaler.planning import pods_to_move

log = logging.getLogger(__name__)

FIRST_RETRY_DELAY = 1.0
MAX_RETRY_DELAY = 10.0


class DrainError(Exception):
    """The node could not be drained."""


def drain(
        kube: KubeApi,
        node_name: str,
        expected: Collection[Pod],
        timeout: float,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
) -> None:
    """Evict the expected pods and wait until they are gone.

    A PodDisruptionBudget may refuse an eviction; it is retried until
    the timeout.
    """
    expected_uids = {
        pod.uid
        for pod in expected
    }
    evicted: set[str] = set()
    deadline = clock() + timeout
    delay = FIRST_RETRY_DELAY

    while True:
        left = pods_to_move(node_name, kube.list_pods(node_name))
        if not left:
            return
        # Such a pod did not go through the safety checks, so do not
        # touch it.
        if strangers := [
            pod.full_name for pod in left if pod.uid not in expected_uids
        ]:
            raise DrainError(
                f'unexpected pods appeared: {", ".join(strangers)}')
        if clock() >= deadline:
            names = ', '.join(
                pod.full_name
                for pod in left
            )
            raise DrainError(
                f'timed out after {timeout:g}s, pods left: {names}')

        refused = False
        for pod in left:
            if pod.uid in evicted or pod.terminating:
                continue
            if kube.evict(pod):
                log.info('Evicted pod %s from %s', pod.full_name, node_name)
                evicted.add(pod.uid)
            else:
                refused = True
        sleep(min(delay, max(deadline - clock(), 0)))
        delay = (
            min(delay * 2, MAX_RETRY_DELAY) if refused else FIRST_RETRY_DELAY
        )
