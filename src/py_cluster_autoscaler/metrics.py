"""Prometheus metrics."""

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram


class Metrics:
    def __init__(self, registry: CollectorRegistry) -> None:
        self.managed_nodes = Gauge(
            'pca_managed_nodes',
            'Managed instances, including broken ones',
            registry=registry,
        )
        self.upcoming_nodes = Gauge(
            'pca_upcoming_nodes',
            'Managed instances still joining the cluster',
            registry=registry,
        )
        self.min_nodes = Gauge(
            'pca_min_nodes', 'Configured minimum', registry=registry)
        self.max_nodes = Gauge(
            'pca_max_nodes', 'Configured maximum', registry=registry)
        self.candidate_pods = Gauge(
            'pca_candidate_pods',
            'Pending pods marked Unschedulable',
            registry=registry,
        )
        self.ignored_pods = Gauge(
            'pca_ignored_pods',
            'Pending pods that a new node cannot help',
            ['reason'],
            registry=registry,
        )
        self.scale_up = Counter(
            'pca_scale_up',
            'Node creations by result',
            ['result'],
            registry=registry,
        )
        self.scale_down = Counter(
            'pca_scale_down',
            'Node removals by result',
            ['result'],
            registry=registry,
        )
        self.loop_errors = Counter(
            'pca_loop_errors', 'Failed loops', registry=registry)
        self.loop_duration = Histogram(
            'pca_loop_duration_seconds',
            'Loop duration',
            buckets=(0.1, 0.5, 1, 5, 10, 30, 60, 120, 300),
            registry=registry,
        )
        self.last_success = Gauge(
            'pca_last_successful_loop_timestamp_seconds',
            'Unix time of the last loop without errors',
            registry=registry,
        )
        # Show zeros from the start, so that rate() sees the first
        # event.
        for counter in (self.scale_up, self.scale_down):
            for result in ('success', 'failed'):
                counter.labels(result)
