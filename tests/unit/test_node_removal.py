# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Stateful property-based tests for cluster node removal in token_distributor.

The fake k8sd mirrors k8sd/microcluster release-1.36 removal semantics:
* the Kubernetes node is deleted first and a missing node is not an error;
* microcluster membership is removed for control-plane nodes, or for any node when forced;
* a non-forced removal of a node microcluster doesn't know fails with HTTP 500;
* a non-forced removal fails while microcluster membership is inconsistent;
* a forced removal returns success even when part of the cleanup failed, leaving the
  Kubernetes node, the microcluster member, or a datastore member behind.

A datastore member left behind once the microcluster member is gone can't be observed
through the k8sd 1.36 API; the fake assumes at most one such failure per node.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Dict, List, Optional, Set
from unittest import mock

import k8s.node
import ops
import pytest
import token_distributor
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
from k8sd_api_manager import InvalidResponseError, K8sdConnectionError
from pydantic import SecretStr
from token_distributor import (
    REMOVAL_BLOCKED_AFTER,
    ClusterTokenType,
    PendingRemoval,
    TokenCollector,
    TokenDistributor,
    TokenStrategy,
)

CLUSTER_NAME = "k8s-cluster"
LEADER_UNIT = "k8s/0"
FOLLOWER_UNITS = ("k8s/1", "k8s/2")
NODE_NAMES = {"k8s/0": "node-0", "k8s/1": "node-1", "k8s/2": "node-2"}
FAULTS = ("none", "connection", "kubernetes", "microcluster", "datastore", "status-unavailable")


class FakeSecret:
    """In-memory Juju secret with the ops.Secret surface token_distributor uses."""

    def __init__(self, secret_id: str, content: Dict[str, str]):
        self.id = secret_id
        self._revisions: Dict[int, Dict[str, str]] = {1: dict(content)}
        self._latest = 1
        self.removed = False

    def get_content(self, refresh: bool = False) -> Dict[str, str]:
        if self.removed:
            raise ops.SecretNotFoundError()
        return dict(self._revisions[self._latest])

    def set_content(self, content: Dict[str, str]) -> None:
        self._latest += 1
        self._revisions[self._latest] = dict(content)

    def get_info(self):
        return SimpleNamespace(revision=self._latest)

    def remove_revision(self, revision: int) -> None:
        # Juju keeps the latest revision readable; only older ones can be pruned.
        if revision != self._latest:
            self._revisions.pop(revision, None)

    def remove_all_revisions(self) -> None:
        self.removed = True

    def grant(self, relation, unit=None) -> None:
        return None


@dataclass(frozen=True)
class FakeUnit:
    """ops.Unit stand-in."""

    name: str


@dataclass(eq=False)
class FakeApp:
    """ops.Application stand-in that owns Juju secrets."""

    name: str
    secrets: Dict[str, FakeSecret]

    def add_secret(self, content: Dict[str, str]) -> FakeSecret:
        secret = FakeSecret(f"secret:{len(self.secrets) + 1}", content)
        self.secrets[secret.id] = secret
        return secret


@dataclass
class FakeModel:
    """ops.Model stand-in."""

    units: Dict[str, FakeUnit]
    secrets: Dict[str, FakeSecret]

    def get_unit(self, name: str) -> FakeUnit:
        return self.units[name]

    def get_secret(self, id: str) -> FakeSecret:
        secret = self.secrets.get(id)
        if secret is None or secret.removed:
            raise ops.SecretNotFoundError()
        return secret


@dataclass
class FakeRelation:
    """Peer cluster relation stand-in."""

    name: str
    app: FakeApp
    units: Set[FakeUnit]
    data: Dict[object, Dict[str, str]] = field(default_factory=dict)


@dataclass
class FakeCharm:
    """K8sCharmProtocol stand-in."""

    app: FakeApp
    unit: FakeUnit
    model: FakeModel
    kubeconfig: str = "/fake/kubeconfig"

    def get_cluster_name(self) -> str:
        return CLUSTER_NAME


class FakeK8sd:
    """k8sd + microcluster membership with injectable faults on the next request."""

    def __init__(self):
        leader = NODE_NAMES[LEADER_UNIT]
        self.members: Set[str] = {leader}  # microcluster core_cluster_members
        self.datastore: Set[str] = {leader}  # dqlite/etcd membership
        self.k8s_nodes: Set[str] = {leader}
        self.issued_tokens: Dict[str, str] = {}
        self.worker_tokens: Set[str] = set()
        self.fault = "none"
        self.masked: Set[str] = set()

    def create_join_token(self, name: str, worker: bool = False) -> SecretStr:
        token = f"tok-{name}-{len(self.issued_tokens)}"
        self.issued_tokens[token] = name
        if worker:
            self.worker_tokens.add(token)
        return SecretStr(token)

    def join(self, token: str) -> None:
        """Join a node; workers form their own microcluster, so aren't members."""
        node = self.issued_tokens[token]
        self.k8s_nodes.add(node)
        if token not in self.worker_tokens:
            self.members.add(node)
            self.datastore.add(node)

    def remove_node(self, name: str, force: bool = False) -> None:
        if self.fault == "connection":
            raise K8sdConnectionError("transient k8sd connection failure")
        is_control_plane = name in self.members
        self._remove_kubernetes_node(name, force)
        if is_control_plane or force:
            self._remove_member(name, force)

    def _remove_kubernetes_node(self, name: str, force: bool) -> None:
        if self.fault != "kubernetes":
            self.k8s_nodes.discard(name)
        elif not force:
            raise InvalidResponseError(500, "failed to remove node from Kubernetes")

    def _remove_member(self, name: str, force: bool) -> None:
        if not force and self.members != self.datastore:
            raise InvalidResponseError(500, "membership consistency check failed")
        if name not in self.members | self.datastore:
            if not force:
                raise InvalidResponseError(500, f"cluster member {name} not found")
            return
        # A failure leaving only a datastore member behind is invisible to the charm
        # through the k8sd 1.36 API. Assume such failures are transient: at most one per node.
        fault = self.fault
        invisible = name not in self.members or fault == "datastore"
        if invisible and name in self.masked:
            fault = "none"
        if fault in ("microcluster", "datastore"):
            if invisible:
                self.masked.add(name)
            if fault == "datastore":
                self.members.discard(name)
            if not force:
                raise InvalidResponseError(500, f"failed to remove {fault} member")
            return
        self.members.discard(name)
        self.datastore.discard(name)

    def get_cluster_status(self):
        if self.fault == "status-unavailable":
            raise InvalidResponseError(503, "daemon not yet initialized")
        members = [SimpleNamespace(name=n) for n in sorted(self.members)]
        return SimpleNamespace(metadata=SimpleNamespace(status=SimpleNamespace(members=members)))

    def get_cluster_config(self):
        return SimpleNamespace(metadata=SimpleNamespace(status=SimpleNamespace(annotations={})))

    def presence(self, kubeconfig, node: str) -> k8s.node.Presence:
        if node in self.k8s_nodes:
            return k8s.node.Presence.AVAILABLE
        return k8s.node.Presence.UNAVAILABLE


class NodeRemovalMachine(RuleBasedStateMachine):
    """Drive real TokenDistributor/TokenCollector through Juju events and k8sd faults."""

    token_type = ClusterTokenType.CONTROL_PLANE

    def __init__(self):
        super().__init__()
        secrets: Dict[str, FakeSecret] = {}
        self.app = FakeApp("k8s", secrets)
        self.units = {name: FakeUnit(name) for name in NODE_NAMES}
        model = FakeModel(self.units, secrets)
        self.relation = FakeRelation("cluster", self.app, {self.units[u] for u in FOLLOWER_UNITS})
        self.relation.data = {self.app: {}, **{unit: {} for unit in self.units.values()}}
        self.k8sd = FakeK8sd()
        self.distributor = TokenDistributor(
            FakeCharm(self.app, self.units[LEADER_UNIT], model),
            NODE_NAMES[LEADER_UNIT],
            self.k8sd,
        )
        self.collectors = {
            u: TokenCollector(FakeCharm(self.app, self.units[u], model), NODE_NAMES[u])
            for u in FOLLOWER_UNITS
        }
        self.present: Set[str] = set(FOLLOWER_UNITS)
        self.requested: Set[str] = set()
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.first_attempt: Dict[str, datetime] = {}
        self._patches = [
            mock.patch.object(token_distributor, "_utcnow", lambda: self.now),
            mock.patch.object(token_distributor.k8s.node, "present", self.k8sd.presence),
            mock.patch.object(token_distributor.status, "add"),
        ]
        for patch in self._patches:
            patch.start()

    def teardown(self):
        try:
            self._converges_once_faults_stop()
        finally:
            for patch in self._patches:
                patch.stop()

    def _converges_once_faults_stop(self):
        self.k8sd.fault = "none"
        for _ in range(3):
            self._remove(None)
        departed = [u for u in FOLLOWER_UNITS if u not in self.present]
        tracked = {u.name for u in self.distributor.active_nodes(self.relation)}
        assert not tracked.intersection(departed), f"removal never completed for {tracked}"
        for unit in departed:
            node = NODE_NAMES[unit]
            assert node not in self.k8sd.members | self.k8sd.datastore | self.k8sd.k8s_nodes

    def _remove(self, to_remove: Optional[str]) -> List[PendingRemoval]:
        pending = self.distributor.remove_units(
            relation=self.relation,
            token_strategy=TokenStrategy.CLUSTER,
            token_type=self.token_type,
            to_remove=self.units[to_remove] if to_remove else None,
        )
        for p in pending:
            self.first_attempt.setdefault(p.node, self.now)
        return pending

    def _granted(self, unit: str) -> bool:
        return f"{unit}-secret-id" in self.relation.data[self.app]

    def _joined(self, unit: str) -> bool:
        return bool(self.relation.data.get(self.units[unit], {}).get("joined"))

    @precondition(lambda self: any(u not in self.requested for u in self.present))
    @rule(data=st.data())
    def unit_requests_token(self, data):
        unit = data.draw(st.sampled_from(sorted(self.present - self.requested)))
        self.collectors[unit].request(self.relation)
        self.requested.add(unit)

    @precondition(lambda self: bool(self.requested & self.present))
    @rule()
    def leader_allocates_tokens(self):
        self.distributor.allocate_tokens(self.relation, TokenStrategy.CLUSTER, self.token_type)

    @precondition(lambda self: any(self._granted(u) and not self._joined(u) for u in self.present))
    @rule(data=st.data(), join_fails=st.booleans())
    def unit_joins(self, data, join_fails: bool):
        candidates = sorted(u for u in self.present if self._granted(u) and not self._joined(u))
        unit = data.draw(st.sampled_from(candidates))
        try:
            with self.collectors[unit].recover_token(self.relation) as token:
                if join_fails:
                    raise RuntimeError("transient join error")
                self.k8sd.join(token)
        except RuntimeError:
            pass

    @precondition(lambda self: bool(self.present))
    @rule(data=st.data(), fault=st.sampled_from(FAULTS))
    def unit_departs(self, data, fault: str):
        self.depart(data.draw(st.sampled_from(sorted(self.present))), fault)

    @precondition(lambda self: len(self.present) < len(FOLLOWER_UNITS))
    @rule(fault=st.sampled_from(FAULTS))
    def leader_removes_departed(self, fault: str):
        """Any later leader hook retries departed units still tracked in the app databag."""
        self.retry(fault)

    def join_unit(self, unit: str):
        """Take a unit through request, allocation, join and the leader's acknowledgement."""
        self.collectors[unit].request(self.relation)
        self.requested.add(unit)
        self.leader_allocates_tokens()
        with self.collectors[unit].recover_token(self.relation) as token:
            self.k8sd.join(token)
        self.leader_allocates_tokens()

    def depart(self, unit: str, fault: str) -> List[PendingRemoval]:
        """relation-departed: the unit has left, but its data is readable during the hook."""
        self.present.discard(unit)
        self.relation.units.discard(self.units[unit])
        pending = self._leader_removes(fault, unit)
        self.relation.data.pop(self.units[unit], None)
        return pending

    def retry(self, fault: str) -> List[PendingRemoval]:
        return self._leader_removes(fault, None)

    def tracked(self, unit: str) -> bool:
        return unit in {u.name for u in self.distributor.active_nodes(self.relation)}

    def _leader_removes(self, fault: str, departing: Optional[str]) -> List[PendingRemoval]:
        self.k8sd.fault = fault
        pending = self._remove(departing)
        self.k8sd.fault = "none"
        for p in pending:
            waited = self.now - self.first_attempt[p.node]
            assert not p.blocked or waited >= REMOVAL_BLOCKED_AFTER, (
                f"{p.node} reported Blocked after only {waited}"
            )
        return pending

    @rule(minutes=st.integers(min_value=1, max_value=15))
    def time_passes(self, minutes: int):
        self.now += timedelta(minutes=minutes)

    @invariant()
    def forgotten_nodes_are_gone(self):
        """Check a departed unit dropped from the app databag left no trace in the cluster."""
        tracked = {u.name for u in self.distributor.active_nodes(self.relation)}
        for unit in FOLLOWER_UNITS:
            node = NODE_NAMES[unit]
            if unit in self.present or unit in tracked:
                continue
            assert node not in self.k8sd.members, f"{node} forgotten while a k8sd member"
            assert node not in self.k8sd.k8s_nodes, f"{node} forgotten while a Kubernetes node"
            assert node not in self.k8sd.datastore, f"{node} forgotten while a datastore member"


class WorkerRemovalMachine(NodeRemovalMachine):
    """Workers aren't k8sd members; only their Kubernetes node proves removal."""

    token_type = ClusterTokenType.WORKER


SETTINGS = settings(max_examples=500, stateful_step_count=30, deadline=None)
TestNodeRemoval = NodeRemovalMachine.TestCase
TestNodeRemoval.settings = SETTINGS
TestWorkerRemoval = WorkerRemovalMachine.TestCase
TestWorkerRemoval.settings = SETTINGS


@pytest.fixture
def cluster(request):
    """Provide a control-plane removal machine, or a worker one via indirect param."""
    machine = getattr(request, "param", NodeRemovalMachine)()
    yield machine
    for patch in machine._patches:
        patch.stop()


def _gone(machine: NodeRemovalMachine, node: str) -> bool:
    k8sd = machine.k8sd
    return node not in k8sd.members | k8sd.datastore | k8sd.k8s_nodes


def test_transient_failure_keeps_node_for_retry(cluster):
    """A failed remove request leaves the node tracked, and a later hook removes it."""
    cluster.join_unit("k8s/1")
    cluster.depart("k8s/1", "connection")
    assert cluster.tracked("k8s/1") and "node-1" in cluster.k8sd.members

    cluster.retry("none")  # removes the node
    cluster.retry("none")  # forced sweep, then forgotten
    assert not cluster.tracked("k8s/1") and _gone(cluster, "node-1")


def test_forced_removal_leaving_member_is_not_forgotten(cluster):
    """k8sd's 200 on a forced removal doesn't count as removal while the member remains."""
    cluster.join_unit("k8s/1")
    cluster.depart("k8s/1", "microcluster")  # not forced: k8sd reports the failure
    cluster.retry("microcluster")  # forced: k8sd answers 200, the member stays
    cluster.retry("microcluster")
    assert cluster.tracked("k8s/1") and "node-1" in cluster.k8sd.members

    cluster.retry("none")
    cluster.retry("none")
    assert not cluster.tracked("k8s/1") and _gone(cluster, "node-1")


def test_node_already_gone_from_k8sd_completes(cluster):
    """A node k8sd no longer knows doesn't wedge removal on 'not found' errors."""
    cluster.join_unit("k8s/1")
    cluster.k8sd.members.discard("node-1")
    cluster.k8sd.datastore.discard("node-1")

    assert cluster.depart("k8s/1", "none") == [PendingRemoval("node-1", blocked=False)]
    assert cluster.retry("none") == []
    assert not cluster.tracked("k8s/1") and _gone(cluster, "node-1")


def test_datastore_leftover_is_swept_before_forgetting(cluster):
    """A confirmed control-plane removal gets a forced sweep that clears datastore leftovers."""
    cluster.join_unit("k8s/1")
    cluster.depart("k8s/1", "datastore")
    assert "node-1" not in cluster.k8sd.members and "node-1" in cluster.k8sd.datastore
    assert cluster.tracked("k8s/1")

    assert cluster.retry("none") == []
    assert not cluster.tracked("k8s/1") and _gone(cluster, "node-1")


def test_blocked_only_after_removal_stalls(cluster):
    """An unconfirmed removal is Waiting, turns Blocked after the window, and keeps retrying."""
    cluster.join_unit("k8s/1")
    assert cluster.depart("k8s/1", "status-unavailable") == [PendingRemoval("node-1", False)]

    cluster.now += REMOVAL_BLOCKED_AFTER - timedelta(minutes=1)
    assert cluster.retry("status-unavailable") == [PendingRemoval("node-1", False)]
    cluster.now += timedelta(minutes=1)
    assert cluster.retry("status-unavailable") == [PendingRemoval("node-1", True)]

    # confirmation clears Blocked; the forced sweep completes on the next hook
    assert cluster.retry("none") == [PendingRemoval("node-1", False)]
    assert cluster.retry("none") == []
    assert not cluster.tracked("k8s/1") and _gone(cluster, "node-1")


@pytest.mark.parametrize("cluster", [WorkerRemovalMachine], indirect=True)
def test_worker_forgotten_only_once_kubernetes_node_is_gone(cluster):
    """Workers aren't k8sd members; a lingering Kubernetes node keeps them tracked."""
    cluster.join_unit("k8s/1")
    assert "node-1" not in cluster.k8sd.members
    cluster.depart("k8s/1", "kubernetes")
    cluster.retry("kubernetes")  # forced: k8sd answers 200 but the node stays
    assert cluster.tracked("k8s/1") and "node-1" in cluster.k8sd.k8s_nodes

    assert cluster.retry("none") == []
    assert not cluster.tracked("k8s/1") and _gone(cluster, "node-1")
