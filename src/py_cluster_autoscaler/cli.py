"""Command line entry point."""

import argparse
import logging
import os
import signal
import sys
import threading
from dataclasses import replace
from pathlib import Path

from prometheus_client import CollectorRegistry, start_http_server

from py_cluster_autoscaler.autoscaler import Autoscaler
from py_cluster_autoscaler.config import ConfigError, load_config
from py_cluster_autoscaler.interfaces import KubeError, ProviderError
from py_cluster_autoscaler.k3d import K3dProvider
from py_cluster_autoscaler.kube import KubeClient
from py_cluster_autoscaler.metrics import Metrics

log = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    try:
        sys.exit(_run(args))
    except ConfigError as error:
        sys.exit(f'error: invalid configuration: {error}')
    except (KubeError, ProviderError, OSError) as error:
        sys.exit(f'error: {error}')


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog='py-cluster-autoscaler', allow_abbrev=False)
    parser.add_argument(
        '--config', type=Path, required=True, help='path to the YAML config')
    parser.add_argument(
        '--kubeconfig',
        type=Path,
        help='path to a kubeconfig; without it only in-cluster '
        'credentials are used',
    )
    parser.add_argument(
        '--dry-run', action='store_true', help='log decisions, change nothing')
    parser.add_argument(
        '--once', action='store_true', help='run one loop and exit')
    return parser.parse_args(argv)


def _run(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    if args.dry_run:
        config = replace(config, dry_run=True)

    kube = KubeClient.connect(args.kubeconfig)
    provider = K3dProvider(config.k3d)
    provider.check_cluster({
        node.name
        for node in kube.list_nodes()
    })

    registry = CollectorRegistry()
    pod_name, namespace = (
        os.environ.get('POD_NAME'),
        os.environ.get('POD_NAMESPACE'),
    )
    autoscaler = Autoscaler(
        config,
        kube,
        provider,
        Metrics(registry),
        own_pod=f'{namespace}/{pod_name}' if pod_name and namespace else None,
    )
    if args.once:
        return 0 if autoscaler.run_once() else 1

    start_http_server(config.metrics_port, registry=registry)
    log.info(
        'Started, metrics are on port %d, dry-run: %s',
        config.metrics_port,
        config.dry_run,
    )
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    while not stop.is_set():
        autoscaler.run_once()
        stop.wait(config.loop_interval)
    log.info('Stopped')
    return 0
