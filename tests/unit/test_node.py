# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

# pylint: disable=duplicate-code,missing-function-docstring
"""Unit tests for the k8s.node module."""

import subprocess
from pathlib import Path
from unittest import mock

import k8s.node
import pytest

KUBECONFIG = Path("/etc/kubernetes/admin.conf")


@pytest.mark.parametrize(
    "kubectl_result, expected",
    [
        ("node-1", k8s.node.Presence.AVAILABLE),
        ("", k8s.node.Presence.UNAVAILABLE),
        (subprocess.CalledProcessError(1, "kubectl", output=""), k8s.node.Presence.UNRESPONSIVE),
        (subprocess.TimeoutExpired("kubectl", 30), k8s.node.Presence.UNRESPONSIVE),
        (FileNotFoundError(), k8s.node.Presence.UNRESPONSIVE),
    ],
)
def test_present(kubectl_result, expected):
    with mock.patch("k8s.node.kubectl") as kubectl:
        if isinstance(kubectl_result, Exception):
            kubectl.side_effect = kubectl_result
        else:
            kubectl.return_value = kubectl_result
        assert k8s.node.present(KUBECONFIG, "node-1") == expected


def test_present_missing_node_is_not_an_error():
    """Ask kubectl for an empty answer, since it reports a missing node on stderr only."""
    with mock.patch("k8s.node.kubectl", return_value="") as kubectl:
        k8s.node.present(KUBECONFIG, "node-1")
    assert "--ignore-not-found" in kubectl.call_args.args
