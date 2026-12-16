# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Token Distributor module."""

import contextlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum, auto
from typing import Dict, Generator, List, Optional, Union

import charms.contextual_status as status
import k8s.node
import ops
from charms.contextual_status import ReconcilerError
from k8sd_api_manager import (
    InvalidResponseError,
    K8sdAPIManager,
    K8sdConnectionError,
)
from literals import (
    ANNOTATION_SKIP_CLEANUP_KUBERNETES_NODE,
    CLUSTER_CLUSTER_NAME,
    CLUSTER_JOINED,
    CLUSTER_NODE_NAME,
    CLUSTER_NODE_REMOVAL,
    CLUSTER_SECRET_ID,
    CLUSTER_TOKEN_FAILURE,
)
from protocols import K8sCharmProtocol
from pydantic import (
    BaseModel,
    Field,
    SecretStr,
    ValidationError,
    field_serializer,
    field_validator,
)

log = logging.getLogger(__name__)

UNIT_RE = re.compile(r"^k8s(-worker)?/\d+$")
# How long a node removal may stay unconfirmed before the charm reports Blocked
REMOVAL_BLOCKED_AFTER = timedelta(minutes=10)


def _utcnow() -> datetime:
    """Return the current time, timezone aware."""
    return datetime.now(timezone.utc)


class NodeRemoval(BaseModel):
    """Progress of a node removal, kept in the app databag until removal completes.

    Attributes:
        since (datetime): When the first removal attempt was made.
        attempts (int): How many removal attempts went unconfirmed.
        confirmed (bool): The node was confirmed gone; one forced removal still
            follows, because k8sd reports a forced removal as successful even when
            it left a datastore member behind.
    """

    since: datetime
    attempts: int = 0
    confirmed: bool = False


@dataclass(frozen=True)
class PendingRemoval:
    """A node whose removal from the cluster isn't complete.

    Attributes:
        node (str): The node name.
        blocked (bool): The removal stayed unconfirmed past REMOVAL_BLOCKED_AFTER.
    """

    node: str
    blocked: bool


class TokenFailure(BaseModel):
    """Model for token failure.

    This objects stores information about token failures in a relation.

    The joiner creates one of these when it fails to join the cluster
    and will store it in its unit relation data in 'token-failure' key.
    When the leader sees this failure and the revision matches the one
    in the secret, it will generate a new token and update the secret.

    Attributes:
        revision (int): The revision number of the token provided in the juju-secret
        error (str): The error message associated with the token of the same revision
    """

    revision: int
    error: str


class TokenContent(BaseModel):
    """Model for token data for the relation's secret.

    When serialized, this will be a object with the following fields:
        revision (str): The revision number of the token as a string
        token (str): The token string, expose

        whether serialized to json or to a dict -- always a dict[str,str]

    When deserialized, this will be a object with the following fields:
        revision (int): The revision number of the token as an int
        token (SecretStr): The token string, exposed as a SecretStr for security
    """

    revision: int = Field(default=0)
    token: SecretStr

    @field_validator("revision", mode="before", json_schema_input_type=Union[int, str])
    @classmethod
    def as_int(cls, v: str):
        """Convert revision to int."""
        return int(v)

    @field_serializer("revision", when_used="always")
    def _revision_as_str(self, v: int) -> str:
        """Convert revision to str for serialization."""
        return str(v)

    @field_serializer("token", when_used="always")
    def _token_as_str(self, v: SecretStr) -> str:
        """Expose token to str for serialization."""
        return v.get_secret_value()

    @classmethod
    def load_from_secret(cls, secret: ops.Secret) -> "TokenContent":
        """Load TokenContent from a juju secret."""
        content = secret.get_content(refresh=True)
        return cls.model_validate(content)


def _get_token_failure(relation: ops.Relation, unit: ops.Unit) -> Optional[TokenFailure]:
    """Get the token failure for a unit on this relation.

    Args:
        relation (ops.Relation): Which relation (cluster or k8s-cluster)
        unit (ops.Unit): The unit the secret is intended for

    Returns:
        TokenFailure: The token failure for the unit, if any
    """
    if token_failure_str := relation.data[unit].get(CLUSTER_TOKEN_FAILURE):
        return TokenFailure.model_validate_json(token_failure_str)
    return None


def _set_token_failure(
    relation: ops.Relation, unit: ops.Unit, token_failure: Optional[TokenFailure]
) -> None:
    """Set the token failure for a unit on this relation.

    Args:
        relation (ops.Relation): Which relation (cluster or k8s-cluster)
        unit (ops.Unit): The unit the secret is intended for
        token_failure (TokenFailure): The token failure information
    """
    if token_failure:
        relation.data[unit][CLUSTER_TOKEN_FAILURE] = token_failure.model_dump_json()
    else:
        relation.data[unit].pop(CLUSTER_TOKEN_FAILURE, None)


class TokenStrategy(Enum):
    """Enumeration defining strategy for token creation.

    Attributes:
        CLUSTER: Strategy for creating cluster tokens.
        COS: Strategy for creating COS tokens.
    """

    CLUSTER = auto()
    COS = auto()


class ClusterTokenType(Enum):
    """Enumeration defining types for cluster tokens.

    Attributes:
        CONTROL_PLANE: Token type for control plane.
        WORKER: Token type for worker nodes.
        NONE: No specific token type.
    """

    CONTROL_PLANE = "control-plane"
    WORKER = "worker"
    NONE = ""


class TokenManager:
    """Base class for managing tokens.

    Attributes:
        allocator_needs_tokens: Whether the allocating node needs a token to join
        strategy: The token strategy for token creation.
        revoke_on_join: Whether to revoke a token after node joins.
        confirms_removal: Whether an accepted remove request must be confirmed
            against cluster membership before the node is forgotten.
    """

    allocator_needs_tokens: bool
    strategy: TokenStrategy
    revoke_on_join: bool
    confirms_removal: bool

    def __init__(self, api_manager: K8sdAPIManager):
        """Initialize a ClusterTokenManager instance.

        Args:
            api_manager (K8sdAPIManager): An K8sdAPIManager object for interacting with k8sd API.
        """
        self.api_manager = api_manager

    def create(self, name: str, token_type: ClusterTokenType) -> SecretStr:
        """Create a cluster token."""
        raise NotImplementedError

    def remove(self, name: str, secret: Optional[ops.Secret], force: bool) -> bool:
        """Request removal of a token, returning whether k8sd accepted the request."""
        raise NotImplementedError

    def grant(
        self,
        relation: ops.Relation,
        charm: ops.CharmBase,
        unit: ops.Unit,
        secret: ops.Secret,
    ):
        """Share and grant a secret with a unit on this relation.

        Args:
            relation (ops.Relation): Which relation
            charm (ops.CharmBase): A charm object representing the current charm.
            unit (ops.Unit): The unit the secret is intended for
            secret (ops.Secret): The secret to share over the relation
        """
        secret_key = CLUSTER_SECRET_ID.format(unit.name)
        log.info(
            "Grant %s token for '%s' on %s",
            self.strategy.name.title(),
            secret_key,
            relation.name,
        )
        if secret.id is None:
            raise ReconcilerError("Secret ID is None, cannot grant secret")

        relation.data[charm.unit].pop(secret_key, None)
        relation.data[charm.app][secret_key] = secret.id
        if relation.app != charm.app:
            # Peer units can read app secrets already; Juju 4 rejects peer grants.
            secret.grant(relation, unit=unit)

    def revoke(self, relation: ops.Relation, charm: ops.CharmBase, unit: ops.Unit) -> None:
        """Revoke a secret offered to a unit on this relation.

        Args:
            relation (ops.Relation): Which relation
            charm (ops.CharmBase): A charm object representing the current charm.
            unit (ops.Unit): The unit the secret is intended for
        """
        secret_key = CLUSTER_SECRET_ID.format(unit.name)
        log.info(
            "Revoke %s token for '%s' on %s",
            self.strategy.name.title(),
            secret_key,
            relation.name,
        )

        by_app = relation.data[charm.app].pop(secret_key, None)
        by_unit = relation.data[charm.unit].pop(secret_key, None)

        if juju_secret := (by_app or by_unit):
            secret = charm.model.get_secret(id=juju_secret)
            secret.remove_all_revisions()

    def get_juju_secret(
        self, relation: ops.Relation, charm: ops.CharmBase, unit: ops.Unit
    ) -> Optional[ops.Secret]:
        """Lookup juju secret offered to a unit on this relation.

        Args:
            relation (ops.Relation): Which relation (cluster or k8s-cluster)
            charm (ops.CharmBase): A charm object representing the current charm.
            unit (ops.Unit): The unit the secret is intended for

        Returns:
            secret_id (None | ops.Secret) if on the relation
        """
        secret_key = CLUSTER_SECRET_ID.format(unit.name)
        by_app = relation.data[charm.app].get(secret_key)
        by_unit = relation.data[charm.unit].get(secret_key)
        juju_secret = by_app or by_unit

        log.info(
            "%s %s token for '%s' on %s",
            "Found" if juju_secret else "Didn't find",
            self.strategy.name.title(),
            secret_key,
            relation.name,
        )
        if juju_secret:
            return charm.model.get_secret(id=juju_secret)
        return None


class ClusterTokenManager(TokenManager):
    """Class for managing cluster tokens."""

    allocator_needs_tokens: bool = False
    revoke_on_join = True
    confirms_removal = True
    strategy: TokenStrategy = TokenStrategy.CLUSTER

    def create(self, name: str, token_type: ClusterTokenType) -> SecretStr:
        """Create a cluster token.

        Args:
            name (str): The name of the node.
            token_type (ClusterTokenType): The type of cluster token.

        Returns:
            SecretStr: The created cluster token.
        """
        worker = token_type == ClusterTokenType.WORKER
        return self.api_manager.create_join_token(name, worker=worker)

    def remove(self, name: str, secret: Optional[ops.Secret], force: bool) -> bool:
        """Request k8sd to remove a node from the cluster.

        An accepted request doesn't prove removal: a forced removal reports
        success even when parts of the cleanup failed.

        Args:
            name (str):                     The name of the node.
            secret (Optional[ops.Secret]):  The secret holding the node's join token
            force (bool):                   Remove on a best-effort basis

        Returns:
            bool: True if k8sd accepted the request
        """
        try:
            self.api_manager.remove_node(name, force=force)
        except (K8sdConnectionError, InvalidResponseError) as e:
            log.warning("Remove_Node %s (force=%s) failed: %s", name, force, e)
            return False
        return True


class CosTokenManager(TokenManager):
    """Class for managing COS tokens."""

    allocator_needs_tokens: bool = True
    revoke_on_join = False
    confirms_removal = False
    strategy: TokenStrategy = TokenStrategy.COS

    def create(self, name: str, token_type: ClusterTokenType) -> SecretStr:
        """Create a COS token.

        Args:
            name (str): The name of the node.
            token_type (ClusterTokenType): The type of cluster token (ignored)

        Returns:
            SecretStr: The created COS token.
        """
        # pylint: disable=unused-argument
        return self.api_manager.request_auth_token(
            username=f"system:cos:{name}", groups=["system:cos"]
        )

    def remove(self, name: str, secret: Optional[ops.Secret], force: bool) -> bool:
        """Revoke a COS auth token.

        Args:
            name (str):                   The name of the node.
            secret (Optional[ops.Secret]): The secret to revoke
            force (bool):                 Unused; revocation has no best-effort mode

        Returns:
            bool: True if the token is revoked or there was none
        """
        # pylint: disable=unused-argument
        if not secret:
            return True
        content = TokenContent.load_from_secret(secret)
        try:
            self.api_manager.revoke_auth_token(content.token.get_secret_value())
        except (K8sdConnectionError, InvalidResponseError) as e:
            log.warning("Revoke_Auth_Token %s failed: %s", name, e)
            return False
        return True


class TokenCollector:
    """Helper class for collecting tokens for units in a relation."""

    def __init__(self, charm: K8sCharmProtocol, node_name: str):
        """Initialize a TokenCollector instance.

        Args:
            charm (CharmBase): A charm object representing the current charm.
            node_name (str): current node's name
        """
        self.charm = charm
        self.node_name = node_name

    def request(self, relation: ops.Relation):
        """Ensure this unit is requesting a token.

        Args:
            relation (ops.Relation): The relation on which to request
        """
        # the presence of node-name is used to request a token
        relation.data[self.charm.unit][CLUSTER_NODE_NAME] = self.node_name

    def cluster_name(self, relation: ops.Relation, local: bool) -> str:
        """Get the cluster name from this relation.

        Args:
            relation (ops.Relation): The relation to check
            local (bool):
                True  - Cached through this unit's "joined" field
                        should only be called when certain this unit is clustered
                False - Considers only the connected unit's "cluster-name" field

        Returns:
            the recovered cluster name from existing relations

        Raises:
            ReconcilerError: If fails to find 1 relation-name:cluster-name.
        """
        cluster_name: Optional[str] = ""
        if not local:
            # recover_cluster_name from a consensus of all units
            values = set()
            for unit in relation.units:
                if value := relation.data[unit].get(CLUSTER_CLUSTER_NAME):
                    values |= {value}
            if values:
                if len(values) != 1:
                    raise ReconcilerError(
                        f"Failed to find 1 {relation.name}:{CLUSTER_CLUSTER_NAME}"
                    )
                (cluster_name,) = values
        elif not (cluster_name := relation.data[self.charm.unit].get(CLUSTER_JOINED)):
            # this unit is not joined
            cluster_name = self.cluster_name(relation, False)
            relation.data[self.charm.unit][CLUSTER_JOINED] = cluster_name
            _set_token_failure(relation, self.charm.unit, None)
        return cluster_name or ""

    @contextlib.contextmanager
    def recover_token(self, relation: ops.Relation) -> Generator[str, None, None]:
        """Request, recover token, and acknowledge token once used.

        Args:
            relation (ops.Relation): The relation to check

        Yields:
            str: extracted token content

        Raises:
            ReconcilerError:
                - If fails to find 1 relation-name:secret-id.
                - If relation-name:secret-key is not valid.
                - If relation-name:token is not valid.
        """
        self.request(relation)

        # Read the secret-id from the relation
        secret_key = CLUSTER_SECRET_ID.format(self.charm.unit.name)
        secret_ids = {
            secret_id
            for unit in relation.units | {self.charm.unit, relation.app}
            if (secret_id := relation.data[unit].get(secret_key))
        }

        if len(secret_ids) != 1:
            raise ReconcilerError(f"Failed to find 1 {relation.name}:{secret_key}")
        (secret_id,) = secret_ids

        try:
            secret = self.charm.model.get_secret(id=secret_id)
        except ops.SecretNotFoundError as e:
            raise ReconcilerError(f"{relation.name}:{secret_key} is deleted") from e

        # Get the content from the secret
        try:
            content = TokenContent.load_from_secret(secret)
        except ValidationError as e:
            raise ReconcilerError(f"{relation.name}:token not valid") from e

        try:
            yield content.token.get_secret_value()
        except Exception as e:
            # Notify the leader that this token failed
            token_failure = TokenFailure(revision=content.revision, error=str(e))
            _set_token_failure(relation, self.charm.unit, token_failure)
            raise e

        # signal that the relation is joined, the token is used
        self.cluster_name(relation, True)


class TokenDistributor:
    """Helper class for distributing tokens to units in a relation."""

    def __init__(self, charm: K8sCharmProtocol, node_name: str, api_manager: K8sdAPIManager):
        """Initialize a TokenDistributor instance.

        Args:
            charm (CharmBase): A charm object representing the current charm.
            node_name (str): current node's name
            api_manager: An K8sdAPIManager object for interacting with k8sd API.
        """
        self.charm = charm
        self.node_name = node_name
        self.api_manager = api_manager
        self.token_strategies: Dict[TokenStrategy, TokenManager] = {
            TokenStrategy.CLUSTER: ClusterTokenManager(api_manager),
            TokenStrategy.COS: CosTokenManager(api_manager),
        }

    def active_nodes(self, relation: ops.Relation):
        """Get nodes from application databag for given relation.

        This method filters out entries in the application databag that are not
        to the cluster units. It uses the regex pattern, which matches patterns
        like k8s/0, k8s-worker/0, etc.

        Args:
            relation (ops.Relation): Which relation (cluster or k8s-cluster)

        Returns:
            dict[Unit, str] each unit's node state
        """
        return {
            self.charm.model.get_unit(str(u)): data
            for u, data in relation.data[self.charm.app].items()
            if UNIT_RE.match(u)
        }

    def drop_node(self, relation: ops.Relation, unit: ops.Unit):
        """Remove nodes from application databag for given units.

        Args:
            relation (ops.Relation): Which relation (cluster or k8s-cluster)
            unit (ops.Unit):         Which unit to drop from the application databag
        """
        relation.data[self.charm.app].pop(unit.name, None)

    def update_node(self, relation: ops.Relation, unit: ops.Unit, state: str):
        """Update node within application databag for given units.

        Args:
            relation (ops.Relation): Which relation (cluster or k8s-cluster)
            unit (ops.Unit):         Which unit to update in the application databag
            state (str):             State of joining the cluster
        """
        relation.data[self.charm.app][unit.name] = state

    def allocate_tokens(  # noqa: C901
        self,
        relation: ops.Relation,
        token_strategy: TokenStrategy,
        token_type: ClusterTokenType = ClusterTokenType.NONE,
    ):
        """Allocate tokens to units in a relation.

        Args:
            relation (ops.Relation): The relation object.
            token_strategy (TokenStrategy): The strategy of token creation.
            token_type (ClusterTokenType): The type of cluster token.
                Defaults to ClusterTokenType.NONE.

        Raises:
            ReconcilerError:
                - If token_strategy is valid.
                - If remote application doesn't exist on relation.
        """
        units = relation.units
        if self.charm.app == relation.app:
            # include self in peer relations
            units |= {self.charm.unit}
        if not relation.app:
            raise ReconcilerError(f"Remote application doesn't exist on {relation.name}")

        # Select the appropriate token creation strategy
        tokenizer = self.token_strategies.get(token_strategy)
        if not tokenizer:
            raise ReconcilerError(f"Invalid token_strategy: {token_strategy}")

        log.info("Allocating %s %s tokens", token_type.name.title(), token_strategy.name.title())
        status.add(
            ops.MaintenanceStatus(
                f"Allocating {token_type.name.title()} {token_strategy.name.title()} tokens"
            )
        )
        local_cluster = self.charm.get_cluster_name()
        relation.data[self.charm.unit][CLUSTER_NODE_NAME] = self.node_name
        relation.data[self.charm.unit][CLUSTER_CLUSTER_NAME] = local_cluster
        if not tokenizer.allocator_needs_tokens:
            # the allocator doesn't need a token to join, mark as already joined
            relation.data[self.charm.unit][CLUSTER_JOINED] = local_cluster

        for unit in units:
            remote_cluster = relation.data[unit].get(CLUSTER_JOINED)
            node = relation.data[unit].get(CLUSTER_NODE_NAME)
            secret = tokenizer.get_juju_secret(relation, self.charm, unit)
            if not node:
                log.info(
                    "Wait for %s token allocation of %s with unit=%s:%s",
                    token_strategy.name.title(),
                    token_type.name.title(),
                    relation.name,
                    unit.name,
                )
                continue  # wait for the joining unit to provide its node-name
            if remote_cluster and remote_cluster != local_cluster:
                # ignore this unit, it's not in our cluster
                log.info(
                    "Ignoring %s token allocation of %s with unit=%s:%s (%s)",
                    token_strategy.name.title(),
                    token_type.name.title(),
                    relation.name,
                    unit.name,
                    node,
                )
                continue  # unit reports it's joined to another cluster
            if remote_cluster == local_cluster:
                # when a unit state it's joined, it accepts
                # ownership of a token. We need to revoke this token
                # if the unit leaves. Let's create a cache in
                # our app's session of this data.
                log.info(
                    "Completed %s token allocation of %s with unit=%s:%s (%s)",
                    token_strategy.name.title(),
                    token_type.name.title(),
                    relation.name,
                    unit.name,
                    node,
                )
                self.update_node(relation, unit, f"joined-{node}")
                if tokenizer.revoke_on_join:
                    tokenizer.revoke(relation, self.charm, unit)
                continue  # unit reports its joined already
            if secret:
                # unit has been assigned a join-token
                failure = _get_token_failure(relation, unit)
                content = TokenContent.load_from_secret(secret)
                if failure and failure.revision == content.revision:
                    # this token resulted in a failure to join on
                    log.info(
                        "Failure for %s token to join on %s unit=%s:%s (%s)",
                        token_strategy.name.title(),
                        token_type.name.title(),
                        relation.name,
                        unit.name,
                        node,
                    )
                    # Prevent secret revision leakage
                    secret.remove_revision(secret.get_info().revision)
                else:
                    log.info(
                        "Waiting for %s token to be recovered %s unit=%s:%s (%s)",
                        token_strategy.name.title(),
                        token_type.name.title(),
                        relation.name,
                        unit.name,
                        node,
                    )
                    continue

            log.info(
                "Updating %s token for %s unit=%s node=%s",
                token_strategy.name.title(),
                token_type.name.title(),
                unit.name,
                node,
            )
            try:
                token = tokenizer.create(node, token_type)
            except InvalidResponseError as e:
                if (
                    token_strategy == TokenStrategy.CLUSTER
                    and e.code == 500
                    and "already part of the cluster" in str(e)
                ):
                    # Stale token-failure retry racing an already-joined node;
                    # treat as joined instead of crashing (mirrors #754's 521 handling).
                    log.info(
                        "%s unit=%s:%s (%s) is already part of the cluster, treating as joined",
                        token_type.name.title(),
                        relation.name,
                        unit.name,
                        node,
                    )
                    self.update_node(relation, unit, f"joined-{node}")
                    if tokenizer.revoke_on_join:
                        tokenizer.revoke(relation, self.charm, unit)
                    continue
                raise
            if not secret:
                content = TokenContent(token=token, revision=0)
                secret = relation.app.add_secret(content.model_dump())
            else:
                content = TokenContent.load_from_secret(secret)
                content.token = token
                content.revision += 1
                secret.set_content(content.model_dump())
            tokenizer.grant(relation, self.charm, unit, secret)
            self.update_node(relation, unit, f"pending-{node}")

    def remove_units(
        self,
        relation: ops.Relation,
        token_strategy: TokenStrategy,
        token_type: ClusterTokenType,
        to_remove: Optional[ops.Unit] = None,
    ) -> List[PendingRemoval]:
        """Remove units' nodes from the cluster and revoke their tokens.

        A unit stays in the app databag until its node is confirmed gone,
        so every reconcile retries the removal.

        Args:
            relation (ops.Relation): The relation object.
            token_strategy (TokenStrategy): The strategy of token creation.
            token_type (ClusterTokenType, optional): The type of cluster token.
                Defaults to ClusterTokenType.NONE.
            to_remove (ops.Unit, optional): unit to ensure its token is revoked

        Returns:
            List[PendingRemoval]: nodes whose removal isn't complete yet

        Raises:
            ReconcilerError: If token_strategy is invalid.
        """
        # any unit currently in the relation
        all_units = relation.units
        if self.charm.app == relation.app:
            # include self in peer relations
            all_units |= {self.charm.unit}

        # any unit in the app_databag, which successfully recovered its token
        app_databag = self.active_nodes(relation)
        joined = set(app_databag.keys())

        # establish the remaining units
        remove = {to_remove} if to_remove else (joined - all_units)
        remaining = joined - remove

        if not remove:
            return []

        log.info(
            "%s Token report for %s \n\tjoined=%s\n\tremoving=%s\n\tremaining=%s",
            token_strategy.name.title(),
            relation.name,
            ",".join(sorted(u.name for u in joined)),
            ",".join(sorted(u.name for u in remove)),
            ",".join(sorted(u.name for u in remaining)),
        )

        status.add(
            ops.MaintenanceStatus(
                f"Revoking {token_type.name.title()} {token_strategy.name.title()} tokens"
            )
        )
        tokenizer = self.token_strategies.get(token_strategy)
        if not tokenizer:
            raise ReconcilerError(f"Invalid token_strategy: {token_strategy}")

        pending: List[PendingRemoval] = []
        for unit in remove:
            if not (node_state := app_databag.get(unit)):
                continue
            state, node = node_state.split("-", 1)
            log.info(
                "Revoking %s, token for %s unit=%s:%s %s node=%s",
                token_strategy.name.title(),
                token_type.name.title(),
                relation.name,
                unit.name,
                state,
                node,
            )
            force = self.node_name == node  # removing myself
            force |= state == "pending"  # on pending tokens
            # if cluster doesn't match
            force |= self.charm.get_cluster_name() != joined_cluster(relation, unit)
            if waiting := self._remove_node(relation, unit, node, force, tokenizer, token_type):
                pending.append(waiting)
        return pending

    def _remove_node(
        self,
        relation: ops.Relation,
        unit: ops.Unit,
        node: str,
        force: bool,
        tokenizer: TokenManager,
        token_type: ClusterTokenType,
    ) -> Optional[PendingRemoval]:
        """Advance one unit's node removal by one step.

        Control-plane nodes confirmed gone get one more forced removal on the next
        reconcile before they're forgotten: k8sd reports a forced removal as
        successful even when it left a datastore member behind.

        Args:
            relation (ops.Relation): Which relation (cluster or k8s-cluster)
            unit (ops.Unit):         The unit being removed
            node (str):              The unit's node name
            force (bool):            Remove on a best-effort basis
            tokenizer (TokenManager): The token manager for the strategy
            token_type (ClusterTokenType): The type of cluster token

        Returns:
            PendingRemoval if the removal isn't complete, otherwise None
        """
        app_data = relation.data[self.charm.app]
        removal_key = CLUSTER_NODE_REMOVAL.format(unit.name)
        if raw := app_data.get(removal_key):
            removal = NodeRemoval.model_validate_json(raw)
        else:
            removal = NodeRemoval(since=_utcnow())

        secret = tokenizer.get_juju_secret(relation, self.charm, unit)
        accepted = tokenizer.remove(node, secret, force or removal.confirmed)
        if tokenizer.confirms_removal:
            gone = self._node_gone(node, token_type, accepted)
            needs_sweep = token_type == ClusterTokenType.CONTROL_PLANE
        else:
            gone, needs_sweep = accepted, False

        swept = removal.confirmed and accepted
        if gone and (swept or not needs_sweep):
            self.drop_node(relation, unit)
            tokenizer.revoke(relation, self.charm, unit)
            app_data.pop(removal_key, None)
            return None

        stalled = not gone or removal.confirmed  # unconfirmed, or the sweep wasn't accepted
        if stalled:
            removal.attempts += 1
        else:
            log.info("Node %s confirmed removed; forcing removal once more", node)
        removal.confirmed = gone
        app_data[removal_key] = removal.model_dump_json()

        blocked = stalled and _utcnow() - removal.since >= REMOVAL_BLOCKED_AFTER
        if blocked:
            log.error(
                "Node %s not removed after %d attempts since %s",
                node,
                removal.attempts,
                removal.since.isoformat(),
            )
        return PendingRemoval(node=node, blocked=blocked)

    def _node_gone(self, node: str, token_type: ClusterTokenType, accepted: bool) -> bool:
        """Confirm a node is gone from k8sd membership and from Kubernetes.

        Workers aren't k8sd cluster members, so only their Kubernetes node is checked.

        Args:
            node (str): The node name
            token_type (ClusterTokenType): The type of cluster token
            accepted (bool): Whether k8sd accepted the latest remove request

        Returns:
            bool: True only when the node is confirmed gone
        """
        if token_type == ClusterTokenType.CONTROL_PLANE and not self._absent_from_members(node):
            return False
        presence = k8s.node.present(self.charm.kubeconfig, node)
        if presence == k8s.node.Presence.UNAVAILABLE:
            return True
        if presence == k8s.node.Presence.UNRESPONSIVE:
            log.warning("Cannot confirm removal of %s: Kubernetes API unresponsive", node)
            return False
        # k8sd only leaves the Kubernetes node in place when told to by annotation
        if not self._skips_node_cleanup():
            return False
        return token_type == ClusterTokenType.CONTROL_PLANE or accepted

    def _absent_from_members(self, node: str) -> bool:
        """Confirm a node is not a k8sd cluster member.

        Args:
            node (str): The node name

        Returns:
            bool: True only when k8sd lists the members and the node isn't among them
        """
        try:
            cluster = self.api_manager.get_cluster_status()
        except (K8sdConnectionError, InvalidResponseError) as e:
            log.warning("Cannot confirm removal of %s: %s", node, e)
            return False
        members = cluster.metadata.status.members if cluster.metadata else None
        if members is None:
            log.warning("Cannot confirm removal of %s: k8sd reported no members", node)
            return False
        return all(member.name != node for member in members)

    def _skips_node_cleanup(self) -> bool:
        """Whether k8sd is configured to keep Kubernetes nodes on removal.

        Returns:
            bool: True if the skip-cleanup cluster annotation is set
        """
        try:
            config = self.api_manager.get_cluster_config()
        except (K8sdConnectionError, InvalidResponseError) as e:
            log.warning("Cannot read cluster annotations: %s", e)
            return False
        annotations = config.metadata.status.annotations or {}
        return ANNOTATION_SKIP_CLEANUP_KUBERNETES_NODE in annotations


def joined_cluster(relation: ops.Relation, unit: ops.Unit) -> Optional[str]:
    """Get the cluster name from this relation.

    Args:
        relation (ops.Relation): The relation to check
        unit (ops.Unit): The unit to check

    Returns:
        the recovered cluster name from existing relations
    """
    if data := relation.data.get(unit):
        return data.get(CLUSTER_JOINED)
    return None
