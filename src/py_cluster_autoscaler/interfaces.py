"""Interfaces between the autoscaler logic and the outside world."""

from collections.abc import Collection
from dataclasses import dataclass
from typing import Protocol

from py_cluster_autoscaler.model import Node, Pod


class KubeError(Exception):
    """A Kubernetes API call failed."""


class ProviderError(Exception):
    """A node provider call failed."""


class DeletionUnconfirmedError(ProviderError):
    """Deletion was requested, but the provider could not say whether it happened."""


@dataclass(frozen=True)
class Instance:
    """A machine owned by the autoscaler. Its name equals the Kubernetes node name."""

    name: str
    created: float  # Unix time


class NodeProvider(Protocol):
    def list_instances(self) -> list[Instance]:
        """Return managed instances, including ones that are broken or still starting."""

    def create_instance(self) -> str:
        """Create one instance and return its name."""

    def delete_instance(self, name: str) -> None:
        """Delete a managed instance and confirm that it is gone."""

    def owns_name(self, name: str) -> bool:
        """Tell whether the name matches the naming scheme of managed instances."""

    def check_cluster(self, node_names: Collection[str]) -> None:
        """Raise ProviderError unless these Kubernetes nodes belong to the provider's cluster."""


class KubeApi(Protocol):
    def list_nodes(self) -> list[Node]: ...

    def list_pods(self, node_name: str | None = None) -> list[Pod]: ...

    def cordon(self, node_name: str) -> None:
        """Make the node unschedulable and mark that the autoscaler did it."""

    def uncordon(self, node_name: str) -> None:
        """Undo cordon() and remove the mark."""

    def evict(self, pod: Pod) -> bool:
        """Ask for eviction. Return False if it is refused for now, for example by a PDB."""

    def delete_node(self, node_name: str) -> None:
        """Delete the Node object; a missing one is not an error."""
