#!/usr/bin/env python3

# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

# pylint: disable=duplicate-code
"""Integration tests."""

import logging
import re
from collections import Counter

import jubilant
import pytest
import storage
from helpers import fast_forward, wait_active
from kubernetes.client import ApiClient, CoreV1Api, StorageV1Api
from kubernetes.client import models as k8s_models
from literals import ONE_MIN
from tenacity import Retrying, before_sleep_log, stop_after_attempt, wait_fixed

# This pytest mark configures the test environment to use the Canonical Kubernetes
# bundle with ceph, for all the test within this module.
# The ceph-mon charm relies on leader-get/leader-set, removed in Juju 4.
APPS = ["k8s"]
pytestmark = [
    pytest.mark.bundle(file="test-bundle-ceph.yaml", apps_local=APPS),
    pytest.mark.architecture("amd64"),
    pytest.mark.juju_major(3),
]
CEPH_CSI_MISSING_NS = re.compile(r"Missing namespace '(\S+)'")
RBD_PLUGIN_SELECTOR = "app=csi-rbdplugin"
log = logging.getLogger(__name__)


def _load_rbd_module(k8s_cluster: jubilant.Juju, units: list[str]) -> None:
    """Load the rbd kernel module on the k8s machines.

    ceph-csi's node plugin runs "modprobe rbd" from inside its own container. Its kmod is
    too old to decompress the zstd-compressed modules that 24.04 ships, so it hands the
    still-compressed file to the kernel, which (under the LXD VM's secure boot) rejects it
    as unsigned:

        modprobe: ERROR: could not insert 'rbd': Key was rejected by service

    The container then exits and crash-loops, so rbd.csi.ceph.com is never registered
    with kubelet and every RBD volume fails to mount. Loading the module from the host,
    whose modprobe does understand zstd, turns the container's modprobe into a no-op.

    Args:
        k8s_cluster: Jubilant Juju instance with the cluster deployed.
        units: Kubernetes Juju unit names to load the module on.
    """
    for unit in units:
        log.info("Loading the rbd kernel module on %s", unit)
        k8s_cluster.exec("modprobe rbd", unit=unit)


def _is_pod_ready(pod: k8s_models.V1Pod) -> bool:
    """Return whether a pod is running (not terminating) with all containers ready."""
    if pod.metadata.deletion_timestamp is not None:
        return False
    statuses = (pod.status.container_statuses or []) if pod.status else []
    ready = [c for c in statuses if c.ready]
    return bool(pod.spec.containers) and len(ready) == len(pod.spec.containers)


def _csi_namespace(k8s_cluster: jubilant.Juju, app: str) -> str:
    """Return the Kubernetes namespace configured for a ceph-csi application."""
    config = k8s_cluster.config(app) or {}
    return str(config.get("namespace") or "default")


def _wait_rbd_plugins_ready(v1: CoreV1Api, expected_pods_by_ns: dict[str, int]) -> None:
    """Restart unready csi-rbdplugin pods and wait until all expected pods are ready.

    Pods created before the host loaded rbd (for example in the default namespace) may
    already be in CrashLoopBackOff; deleting unready pods lets the DaemonSet recreate
    them without waiting out the backoff.

    Args:
        v1: The Kubernetes core API.
        expected_pods_by_ns: Minimum csi-rbdplugin pod count expected per namespace.
    """
    for namespace in expected_pods_by_ns:
        for pod in v1.list_namespaced_pod(namespace, label_selector=RBD_PLUGIN_SELECTOR).items:
            if not _is_pod_ready(pod) and pod.metadata.deletion_timestamp is None:
                log.info(
                    "Deleting unready pod %s/%s so the DaemonSet recreates it",
                    namespace,
                    pod.metadata.name,
                )
                v1.delete_namespaced_pod(pod.metadata.name, namespace)

    for attempt in Retrying(
        reraise=True,
        stop=stop_after_attempt(30),
        wait=wait_fixed(10),
        before_sleep=before_sleep_log(log, logging.WARNING),
    ):
        with attempt:
            for namespace, expected_pods in expected_pods_by_ns.items():
                pods = v1.list_namespaced_pod(namespace, label_selector=RBD_PLUGIN_SELECTOR).items
                assert len(pods) >= expected_pods, (
                    f"Expected at least {expected_pods} csi-rbdplugin pods in namespace "
                    f"{namespace}, found {len(pods)}"
                )
                for pod in pods:
                    assert _is_pod_ready(pod), (
                        f"Pod {namespace}/{pod.metadata.name} is not ready yet"
                    )


@pytest.fixture(scope="module")
def ready_csi_apps(k8s_cluster: jubilant.Juju, api_client: ApiClient, timeout: int) -> None:
    """Wait for the CSI apps to be ready.

    Args:
        k8s_cluster: Jubilant Juju instance with the cluster deployed.
        api_client: The Kubernetes API client.
        timeout: Timeout in minutes.
    """
    v1 = CoreV1Api(api_client)
    status = k8s_cluster.status()
    csi_apps = [name for name, app in status.apps.items() if app.charm_name == "ceph-csi"]
    assert csi_apps, "No ceph-csi applications found in the model"
    k8s_units = [unit for app in APPS for unit in status.get_units(app)]
    assert k8s_units, f"No units found for {APPS}"

    for app in csi_apps:
        # ceph-csi is subordinate, so its units live under the principal's units.
        for unit in status.get_units(app).values():
            if match := CEPH_CSI_MISSING_NS.match(unit.workload_status.message):
                namespace = match.group(1)
                v1.create_namespace(
                    body=k8s_models.V1Namespace(metadata=k8s_models.V1ObjectMeta(name=namespace))
                )
                break

    _load_rbd_module(k8s_cluster, k8s_units)

    with fast_forward(k8s_cluster, ONE_MIN):
        wait_active(k8s_cluster, *csi_apps, timeout=timeout * 60)

    expected_pods_by_ns = {
        ns: count * len(k8s_units)
        for ns, count in Counter(_csi_namespace(k8s_cluster, app) for app in csi_apps).items()
    }
    _wait_rbd_plugins_ready(v1, expected_pods_by_ns)


@pytest.mark.usefixtures("ready_csi_apps")
def test_ceph_sc(k8s_cluster: jubilant.Juju, api_client: ApiClient):
    """Test that a ceph storage class is available and validate pv attachments."""
    v1 = StorageV1Api(api_client)
    classes = v1.list_storage_class()
    ceph_classes = [sc for sc in classes.items if "ceph" in sc.metadata.name]
    assert len(ceph_classes) > 0, "No ceph storage classes found"
    for sc in ceph_classes:
        definition = storage.StorageProviderTestDefinition(
            "ceph", sc.metadata.name, sc.provisioner, k8s_cluster
        )
        storage.exec_storage_class(definition, api_client)
