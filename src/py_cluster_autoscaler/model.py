"""Pods and nodes reduced to the fields that scaling decisions need."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import ROUND_CEILING
from typing import Any

from kubernetes.utils.quantity import parse_quantity

MANAGED_LABEL = 'py-cluster-autoscaler/managed'
CORDON_ANNOTATION = 'py-cluster-autoscaler/cordoned'
MIRROR_ANNOTATION = 'kubernetes.io/config.mirror'
CONTROL_PLANE_LABELS = (
    'node-role.kubernetes.io/control-plane',
    'node-role.kubernetes.io/master',
    'node-role.kubernetes.io/etcd',
)
# Taints that a node carries for a moment while it joins the cluster.
JOINING_TAINTS = (
    'node.kubernetes.io/not-ready',
    'node.cloudprovider.kubernetes.io/uninitialized',
)

type Json = Mapping[str, Any]


@dataclass(frozen=True)
class Resources:
    """CPU in millicores, memory in bytes, and pod slots."""

    cpu: int = 0
    memory: int = 0
    pods: int = 0

    @classmethod
    def parse(cls, quantities: Json, pods: int = 0) -> Resources:
        cpu = parse_quantity(quantities.get('cpu', 0)) * 1000
        memory = parse_quantity(quantities.get('memory', 0))
        return cls(
            int(cpu.to_integral_value(ROUND_CEILING)),
            int(memory.to_integral_value(ROUND_CEILING)),
            pods,
        )

    def __add__(self, other: Resources) -> Resources:
        return Resources(
            self.cpu + other.cpu,
            self.memory + other.memory,
            self.pods + other.pods,
        )

    def __sub__(self, other: Resources) -> Resources:
        return Resources(
            self.cpu - other.cpu,
            self.memory - other.memory,
            self.pods - other.pods,
        )

    def fits_in(self, free: Resources) -> bool:
        # A resource that is not requested fits even where usage already
        # exceeds capacity.
        return all(
            need == 0 or need <= have
            for need, have in (
                (self.cpu, free.cpu),
                (self.memory, free.memory),
                (self.pods, free.pods),
            )
        )

    def minimum(self, other: Resources) -> Resources:
        return Resources(
            min(self.cpu, other.cpu),
            min(self.memory, other.memory),
            min(self.pods, other.pods),
        )

    def maximum(self, other: Resources) -> Resources:
        return Resources(
            max(self.cpu, other.cpu),
            max(self.memory, other.memory),
            max(self.pods, other.pods),
        )


def total(items: Iterable[Resources]) -> Resources:
    return sum(items, Resources())


@dataclass(frozen=True)
class Pod:
    namespace: str
    name: str
    uid: str
    request: Resources
    node_name: str | None = None
    phase: str = 'Pending'
    terminating: bool = False
    unschedulable: bool = False
    owner_kind: str | None = None
    owner_uid: str | None = None
    mirror: bool = False
    local_storage: bool = False
    unsupported: str | None = (
        None  # why the scheduling simulation cannot handle this pod
    )

    @property
    def full_name(self) -> str:
        return f'{self.namespace}/{self.name}'

    @property
    def completed(self) -> bool:
        return self.phase in ('Succeeded', 'Failed')

    @property
    def tied_to_node(self) -> bool:
        """DaemonSet and static pods live and die with their node."""
        return self.mirror or self.owner_kind == 'DaemonSet'

    @property
    def is_candidate(self) -> bool:
        return (
            self.phase == 'Pending'
            and self.node_name is None
            and not self.terminating
            and self.unschedulable
        )

    @classmethod
    def from_api(cls, data: Json) -> Pod:
        meta, spec, status = (
            data['metadata'],
            data['spec'],
            data.get('status') or {},
        )
        owner: Json = next(
            (
                ref
                for ref in meta.get('ownerReferences') or ()
                if ref.get('controller')
            ),
            {},
        )
        return cls(
            namespace=meta['namespace'],
            name=meta['name'],
            uid=meta['uid'],
            request=effective_request(spec),
            node_name=spec.get('nodeName') or None,
            phase=status.get('phase', 'Pending'),
            terminating=bool(meta.get('deletionTimestamp')),
            unschedulable=any(
                condition['type'] == 'PodScheduled'
                and condition['status'] == 'False'
                and condition.get('reason') == 'Unschedulable'
                for condition in status.get('conditions') or ()
            ),
            owner_kind=owner.get('kind'),
            owner_uid=owner.get('uid'),
            mirror=MIRROR_ANNOTATION in (meta.get('annotations') or {}),
            local_storage=any(
                'emptyDir' in volume or 'hostPath' in volume
                for volume in spec.get('volumes') or ()
            ),
            unsupported=unsupported_reason(spec),
        )


@dataclass(frozen=True)
class Node:
    name: str
    allocatable: Resources
    labels: Mapping[str, str] = field(default_factory=dict)
    annotations: Mapping[str, str] = field(default_factory=dict)
    ready: bool = True
    unschedulable: bool = False
    taints: tuple[tuple[str, str], ...] = ()  # (key, effect)

    @property
    def has_managed_label(self) -> bool:
        return self.labels.get(MANAGED_LABEL) == 'true' and not any(
            label in self.labels for label in CONTROL_PLANE_LABELS
        )

    @property
    def cordoned_by_autoscaler(self) -> bool:
        # The mark alone is enough: if it survived a manual uncordon and
        # were ignored, a later cordon by a user would look like ours.
        return CORDON_ANNOTATION in self.annotations

    @property
    def joined(self) -> bool:
        return self.ready and not any(
            key in JOINING_TAINTS for key, _ in self.taints
        )

    @property
    def accepts_pods(self) -> bool:
        return (
            self.ready
            and not self.unschedulable
            and not any(
                effect in ('NoSchedule', 'NoExecute')
                for _, effect in self.taints
            )
        )

    @classmethod
    def from_api(cls, data: Json) -> Node:
        meta, spec, status = (
            data['metadata'],
            data.get('spec') or {},
            data.get('status') or {},
        )
        allocatable = status.get('allocatable') or {}
        return cls(
            name=meta['name'],
            allocatable=Resources.parse(
                allocatable, pods=int(allocatable.get('pods', 0))),
            labels=meta.get('labels') or {},
            annotations=meta.get('annotations') or {},
            ready=any(
                condition['type'] == 'Ready' and condition['status'] == 'True'
                for condition in status.get('conditions') or ()
            ),
            unschedulable=bool(spec.get('unschedulable')),
            taints=tuple(
                (taint['key'], taint['effect'])
                for taint in spec.get('taints') or ()
            ),
        )


def effective_request(spec: Json) -> Resources:
    """Compute what the scheduler reserves for a pod.

    Init containers run one by one, but sidecars (restartPolicy: Always)
    keep running, so the init phase may need more than the main
    containers do.
    """
    sidecars = peak = Resources()
    for container in spec.get('initContainers') or ():
        request = _requests(container)
        if container.get('restartPolicy') == 'Always':
            sidecars += request
            peak = peak.maximum(sidecars)
        else:
            peak = peak.maximum(sidecars + request)
    running = sidecars + total(_requests(c) for c in spec['containers'])
    # Pods with pod-level requests never trigger scaling, but running
    # ones still use capacity.
    pod_level = _requests(spec)
    overhead = Resources.parse(spec.get('overhead') or {})
    return (
        running.maximum(peak).maximum(pod_level) + overhead + Resources(pods=1)
    )


def _requests(container_or_pod_spec: Json) -> Resources:
    return Resources.parse(
        (container_or_pod_spec.get('resources') or {}).get('requests') or {})


def unsupported_reason(spec: Json) -> str | None:
    """Return the first feature the simulation does not model."""
    affinity = spec.get('affinity') or {}
    volumes = spec.get('volumes') or ()
    containers = [*spec['containers'], *(spec.get('initContainers') or ())]
    required = 'requiredDuringSchedulingIgnoredDuringExecution'

    checks = {
        'node_selector': bool(spec.get('nodeSelector')),
        'node_affinity': bool(
            (affinity.get('nodeAffinity') or {}).get(required)),
        'pod_affinity': any(
            (affinity.get(kind) or {}).get(required)
            for kind in ('podAffinity', 'podAntiAffinity')
        ),
        'topology_spread': any(
            constraint.get('whenUnsatisfiable') == 'DoNotSchedule'
            for constraint in spec.get('topologySpreadConstraints') or ()
        ),
        'host_port': any(
            port.get('hostPort')
            for c in containers
            for port in c.get('ports') or ()
        ),
        'volume': any(
            'persistentVolumeClaim' in v or 'ephemeral' in v for v in volumes
        ),
        'resource_claims': bool(spec.get('resourceClaims')),
        'pod_level_resources': bool(spec.get('resources')),
        'extended_resource': any(
            set((c.get('resources') or {}).get('requests') or {})
            - {'cpu', 'memory'}
            for c in containers
        ),
        'scheduler_name': spec.get('schedulerName', 'default-scheduler')
        != 'default-scheduler',
    }
    return next((
        reason
        for reason, found in checks.items()
        if found
    ), None)
