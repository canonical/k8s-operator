# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

# Learn more about testing at: https://juju.is/docs/sdk/testing

# pylint: disable=duplicate-code,missing-function-docstring
"""Unit tests token_distributor module."""

import json
import unittest.mock as mock
from collections import defaultdict
from pathlib import Path

import ops
import ops.testing
import pytest
import token_distributor
from charm import K8sCharm
from literals import CLUSTER_RELATION


@pytest.fixture(params=["worker", "control-plane"])
def harness(request):
    """Craft a ops test harness.

    Args:
        request: pytest request object
    """
    meta = Path(__file__).parent / "../../charmcraft.yaml"
    if request.param == "worker":
        meta = Path(__file__).parent / "../../../charmcraft.yaml"
    harness = ops.testing.Harness(K8sCharm, meta=meta.read_text())
    harness.begin()
    harness.charm.is_worker = request.param == "worker"
    yield harness
    harness.cleanup()


def test_request(harness):
    """Test request adds node-name."""
    harness.disable_hooks()
    collector = token_distributor.TokenCollector(harness.charm, "my-node")
    relation_id = harness.add_relation("cluster", "remote")
    collector.request(harness.charm.model.get_relation(CLUSTER_RELATION))
    data = harness.get_relation_data(relation_id, harness.charm.unit.name)
    assert data["node-name"] == "my-node"


def test_cluster_name_not_joined(harness):
    """Test cluster name while not bootstrapped."""
    harness.disable_hooks()
    collector = token_distributor.TokenCollector(harness.charm, "my-node")
    relation_id = harness.add_relation("cluster", "remote")
    remote = collector.cluster_name(harness.charm.model.get_relation(CLUSTER_RELATION), False)
    local = collector.cluster_name(harness.charm.model.get_relation(CLUSTER_RELATION), True)
    assert remote == local == ""
    data = harness.get_relation_data(relation_id, harness.charm.unit.name)
    assert not data.get("joined")


def test_cluster_name_joined(harness):
    """Test cluster name while not bootstrapped."""
    harness.disable_hooks()
    collector = token_distributor.TokenCollector(harness.charm, "my-node")
    relation_id = harness.add_relation("cluster", "k8s", unit_data={"cluster-name": "my-cluster"})
    # Fetching the remote doesn't update joined field
    remote = collector.cluster_name(harness.charm.model.get_relation(CLUSTER_RELATION), False)
    assert remote == "my-cluster"
    data = harness.get_relation_data(relation_id, harness.charm.unit.name)
    assert not data.get("joined")

    # Fetching the local does update joined field
    local = collector.cluster_name(harness.charm.model.get_relation(CLUSTER_RELATION), True)
    assert remote == local == "my-cluster"
    data = harness.get_relation_data(relation_id, harness.charm.unit.name)
    assert data["joined"] == "my-cluster"


@pytest.mark.parametrize("revision", [1, "2"])
@pytest.mark.parametrize("token", ["my-token"])
def test_token_content(revision, token):
    """Test token content."""
    as_dict = {"revision": revision, "token": token}
    as_json = json.dumps(as_dict)
    secret = mock.MagicMock(spec=ops.Secret)
    secret.get_content.return_value = as_dict

    content = [
        token_distributor.TokenContent(revision=revision, token=token),
        token_distributor.TokenContent.parse_obj(as_dict),
        token_distributor.TokenContent.parse_raw(as_json),
        token_distributor.TokenContent.load_from_secret(secret),
    ]

    int_rev = int(revision)
    str_rev = str(int_rev)
    for c in content:
        assert c.revision == int_rev
        assert c.token.get_secret_value() == "my-token"
        assert c.dict() == {"revision": str_rev, "token": "my-token"}
        assert c.json() == f'{{"revision": "{str_rev}", "token": "my-token"}}'


@pytest.mark.parametrize(
    "manager_klass",
    [
        token_distributor.ClusterTokenManager,
        token_distributor.CosTokenManager,
    ],
)
def test_token_manager_grant(manager_klass, request, caplog):
    """Test token manager can share into correct relation databag."""
    api_manager_mock = mock.MagicMock(spec=token_distributor.K8sdAPIManager)
    manager = manager_klass(api_manager_mock())
    charm = mock.MagicMock(spec=ops.CharmBase)()
    unit = mock.MagicMock(spec=ops.Unit)()
    secret = mock.MagicMock(spec=ops.Secret)()
    relation = mock.MagicMock()
    relation.name = request.node.name
    relation.data = defaultdict(dict)
    secret_key = token_distributor.CLUSTER_SECRET_ID.format(unit.name)
    relation.data[charm.unit][secret_key] = "my-value"

    caplog.set_level("DEBUG")

    manager.grant(relation, charm, unit, secret)
    assert relation.data[charm.app][secret_key] == secret.id
    assert secret_key not in relation.data[charm.unit]

    title = manager_klass.strategy.name.title()
    assert f"Grant {title} token for '{secret_key}' on {relation.name}" in caplog.text


@pytest.mark.parametrize(
    "manager_klass",
    [
        token_distributor.ClusterTokenManager,
        token_distributor.CosTokenManager,
    ],
)
def test_token_manager_get_revoke(manager_klass, request, caplog):
    """Test token manager can unshare from correct relation databag."""
    api_manager_mock = mock.MagicMock(spec=token_distributor.K8sdAPIManager)
    manager = manager_klass(api_manager_mock())
    charm = mock.MagicMock(spec=ops.CharmBase)()
    unit = mock.MagicMock(spec=ops.Unit)()
    relation = mock.MagicMock()
    relation.name = request.node.name
    relation.data = defaultdict(dict)
    secret_key = token_distributor.CLUSTER_SECRET_ID.format(unit.name)
    relation.data[charm.app][secret_key] = "my-value"
    relation.data[charm.unit][secret_key] = "my-value"
    caplog.set_level("DEBUG")

    secret = manager.get_juju_secret(relation, charm, unit)
    charm.model.get_secret.assert_called_once_with(id="my-value")

    manager.revoke(relation, charm, unit)
    assert secret_key not in relation.data[charm.unit]
    assert secret_key not in relation.data[charm.app]
    secret.remove_all_revisions.assert_called_once_with()

    title = manager_klass.strategy.name.title()
    assert f"Found {title} token for '{secret_key}' on {relation.name}" in caplog.text
    assert f"Revoke {title} token for '{secret_key}' on {relation.name}" in caplog.text


def test_allocate_tokens_duplicate_name_retry_marks_joined(caplog):
    """A stale token-failure retry racing an already-joined node is treated as joined."""
    api_manager_mock = mock.MagicMock(spec=token_distributor.K8sdAPIManager)
    api_manager_mock.create_join_token.side_effect = token_distributor.InvalidResponseError(
        500,
        '\tbody={"error":"a node with this name is already part of the cluster: \\"node-1\\""}',
    )

    charm = mock.MagicMock(spec=ops.CharmBase)()
    charm.get_cluster_name.return_value = "my-cluster"
    charm.app.name = "k8s"
    charm.unit.name = "k8s/0"

    remote_app = mock.MagicMock()
    remote_app.name = "k8s-worker"
    unit = mock.MagicMock(spec=ops.Unit)()
    unit.name = "k8s-worker/1"

    relation = mock.MagicMock()
    relation.name = "k8s-cluster"
    relation.app = remote_app
    relation.units = {unit}
    relation.data = defaultdict(dict)

    node = "node-1"
    relation.data[unit][token_distributor.CLUSTER_NODE_NAME] = node

    secret_key = token_distributor.CLUSTER_SECRET_ID.format(unit.name)
    secret = mock.MagicMock(spec=ops.Secret)
    secret.id = "secret:1"
    secret.get_content.return_value = {"revision": "0", "token": "stale-token"}
    relation.data[charm.app][secret_key] = secret.id
    charm.model.get_secret.return_value = secret

    token_failure = token_distributor.TokenFailure(revision=0, error="boom")
    relation.data[unit][token_distributor.CLUSTER_TOKEN_FAILURE] = token_failure.json()

    distributor = token_distributor.TokenDistributor(charm, "leader-node", api_manager_mock)
    caplog.set_level("INFO")

    distributor.allocate_tokens(
        relation,
        token_distributor.TokenStrategy.CLUSTER,
        token_distributor.ClusterTokenType.WORKER,
    )

    assert relation.data[charm.app][unit.name] == f"joined-{node}"
    assert secret_key not in relation.data[charm.app]
    secret.remove_all_revisions.assert_called_once_with()
    assert "already part of the cluster" in caplog.text


@pytest.mark.parametrize(
    "strategy,status_code",
    [
        (token_distributor.TokenStrategy.COS, 500),
        (token_distributor.TokenStrategy.CLUSTER, 503),
    ],
)
def test_allocate_tokens_duplicate_name_non_cluster_or_non_500_raises(strategy, status_code):
    """COS or non-500 errors are never misclassified as already-joined cluster nodes."""
    error = token_distributor.InvalidResponseError(
        status_code,
        '\tbody={"error":"a node with this name is already part of the cluster: \\"node-1\\""}',
    )
    api_manager_mock = mock.MagicMock(spec=token_distributor.K8sdAPIManager)
    api_manager_mock.create_join_token.side_effect = error
    api_manager_mock.request_auth_token.side_effect = error

    charm = mock.MagicMock(spec=ops.CharmBase)()
    charm.get_cluster_name.return_value = "my-cluster"
    charm.app.name = "k8s"
    charm.unit.name = "k8s/0"

    remote_app = mock.MagicMock()
    remote_app.name = "k8s-worker"
    unit = mock.MagicMock(spec=ops.Unit)()
    unit.name = "k8s-worker/1"

    relation = mock.MagicMock()
    relation.name = "k8s-cluster"
    relation.app = remote_app
    relation.units = {unit}
    relation.data = defaultdict(dict)
    relation.data[unit][token_distributor.CLUSTER_NODE_NAME] = "node-1"

    distributor = token_distributor.TokenDistributor(charm, "leader-node", api_manager_mock)
    with pytest.raises(token_distributor.InvalidResponseError):
        distributor.allocate_tokens(
            relation,
            strategy,
            token_distributor.ClusterTokenType.WORKER,
        )
    assert unit.name not in relation.data[charm.app]
