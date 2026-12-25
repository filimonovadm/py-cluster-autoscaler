"""Builders and in-memory fakes shared by the unit tests."""

from collections.abc import Collection
from dataclasses import replace
from typing import Any

from prometheus_client import CollectorRegistry

from py_cluster_autoscaler.autoscaler import Autoscaler
from py_cluster_autoscaler.config import Config, K3dConfig
from py_cluster_autoscaler.interfaces import Instance
from py_cluster_autoscaler.metrics import Metrics
from py_cluster_autoscaler.model import (
    CORDON_ANNOTATION,
    MANAGED_LABEL,
    Node,
    Pod,
    Resources,
)

GI = 1024**3
START = 1_000_000.0
TEMPLATE = Resources(cpu=2000, memory=4 * GI, pods=10)


def make_config(**changes: Any) -> Config:
    config = Config(
        min_nodes=0,
        max_nodes=5,
        node_template=TEMPLATE,
        k3d=K3dConfig(cluster='demo'),
        scale_up_cooldown=30,
        scale_down_cooldown=60,
        unneeded_time=100,
        provisioning_timeout=180,
        drain_timeout=20,
    )
    return replace(config, **changes)


def make_pod(
        name: str, cpu: int = 100, memory: int = 0, **changes: Any) -> Pod:
    pod = Pod(
        namespace='default',
        name=name,
        uid=f'uid-{name}',
        request=Resources(cpu, memory, 1),
        owner_kind='ReplicaSet',
        owner_uid='uid-replicaset',
    )
    return replace(pod, **changes)


def pending(name: str, cpu: int = 100, memory: int = 0, **changes: Any) -> Pod:
    return make_pod(name, cpu, memory, unschedulable=True, **changes)


def running(
        name: str,
        node: str,
        cpu: int = 100,
        memory: int = 0,
        **changes: Any,
) -> Pod:
    return make_pod(
        name,
        cpu,
        memory,
        **({'node_name': node, 'phase': 'Running'} | changes),
    )


def server(cpu: int = 0, memory: int = 0, pods: int = 0) -> Node:
    """A control-plane node without free space by default."""
    return Node(
        'k3d-demo-server-0',
        Resources(cpu, memory, pods),
        labels={'node-role.kubernetes.io/control-plane': 'true'},
    )


def managed(
        name: str, allocatable: Resources = TEMPLATE, **changes: Any) -> Node:
    return Node(name, allocatable, labels={MANAGED_LABEL: 'true'}, **changes)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeCluster:
    """Kubernetes API and node provider in one object.

    This makes the order of calls visible.
    """

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.nodes: dict[str, Node] = {}
        self.pods: dict[str, Pod] = {}
        self.instances: dict[str, Instance] = {}
        self.calls: list[str] = []  # mutations only
        self.errors: dict[str, Exception] = {}  # method name -> error to raise
        self.refused_evictions = 0
        self.join_immediately = True
        self.created = 0

    def add_node(self, node: Node, age: float = 10_000) -> None:
        self.nodes[node.name] = node
        if node.has_managed_label:
            self.instances[node.name] = Instance(
                node.name, self.clock.now - age)

    def add_pods(self, *pods: Pod) -> None:
        self.pods |= {
            pod.uid: pod
            for pod in pods
        }

    def _fail(self, method: str) -> None:
        if method in self.errors:
            raise self.errors[method]

    def _mutate(self, method: str, target: str = '') -> None:
        self.calls.append(f'{method} {target}'.strip())
        self._fail(method)

    # KubeApi

    def list_nodes(self) -> list[Node]:
        self._fail('list_nodes')
        return list(self.nodes.values())

    def list_pods(self, node_name: str | None = None) -> list[Pod]:
        self._fail('list_pods')
        return [
            p for p in self.pods.values() if node_name in (None, p.node_name)
        ]

    def cordon(self, node_name: str) -> None:
        self._mutate('cordon', node_name)
        self.nodes[node_name] = replace(
            self.nodes[node_name],
            unschedulable=True,
            annotations={CORDON_ANNOTATION: 'true'},
        )

    def uncordon(self, node_name: str) -> None:
        self._mutate('uncordon', node_name)
        self.nodes[node_name] = replace(
            self.nodes[node_name], unschedulable=False, annotations={})

    def evict(self, pod: Pod) -> bool:
        self._mutate('evict', pod.name)
        if self.refused_evictions > 0:
            self.refused_evictions -= 1
            return False
        del self.pods[pod.uid]
        return True

    def delete_node(self, node_name: str) -> None:
        self._mutate('delete_node', node_name)
        self.nodes.pop(node_name, None)

    # NodeProvider

    def list_instances(self) -> list[Instance]:
        self._fail('list_instances')
        return list(self.instances.values())

    def create_instance(self) -> str:
        self._mutate('create_instance')
        self.created += 1
        name = f'new-{self.created}'
        self.instances[name] = Instance(name, self.clock.now)
        if self.join_immediately:
            self.nodes[name] = managed(name)
        return name

    def delete_instance(self, name: str) -> None:
        self._mutate('delete_instance', name)
        del self.instances[name]

    def owns_name(self, name: str) -> bool:
        return name.startswith(('new-', 'node-'))

    def check_cluster(self, node_names: Collection[str]) -> None: ...


class World:
    """An autoscaler wired to fakes."""

    def __init__(self, own_pod: str | None = None, **config: Any) -> None:
        self.clock = Clock()
        self.cluster = FakeCluster(self.clock)
        self.cluster.add_node(server())
        self.registry = CollectorRegistry()
        self.config = make_config(**config)
        self.own_pod = own_pod
        self.restart()

    def restart(self) -> None:
        self.registry = CollectorRegistry()
        self.autoscaler = Autoscaler(
            self.config,
            self.cluster,
            self.cluster,
            Metrics(self.registry),
            own_pod=self.own_pod,
            clock=self.clock,
            sleep=self.clock.sleep,
        )

    def loop(self, after: float = 0) -> bool:
        self.clock.now += after
        return self.autoscaler.run_once()

    def loop_until_unneeded(self) -> bool:
        """Loop until idle nodes are removable, then loop again."""
        self.loop()
        return self.loop(after=self.config.unneeded_time)

    def metric(self, name: str, **labels: str) -> float | None:
        return self.registry.get_sample_value(name, labels)

    @property
    def calls(self) -> list[str]:
        return self.cluster.calls
