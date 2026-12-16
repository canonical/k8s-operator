#!/usr/bin/env python3

# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

# Learn more at: https://juju.is/docs/sdk

"""Snap Installation Module."""

import logging
import re
import shutil
import subprocess
import tarfile
from enum import Enum
from pathlib import Path
from typing import List, Literal, Optional, Tuple, Union

import charmlibs.snap as snap_lib
import yaml
from config.resource import CharmResource
from literals import SUPPORT_SNAP_INSTALLATION_OVERRIDE
from protocols import K8sCharmProtocol
from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
)
from typing_extensions import Annotated

# Log messages can be retrieved using juju debug-log
log = logging.getLogger(__name__)


def _yaml_read(path: Path) -> dict:
    """Read a yaml file into a dictionary.

    Args:
        path: The path to the yaml file
    """
    with path.open(mode="r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _yaml_write(path: Path, content: dict) -> None:
    """Write a dictionary to a yaml file.

    Args:
        path: The path to the yaml file
        content: The dictionary to write
    """
    with path.open(mode="w", encoding="utf-8") as f:
        yaml.safe_dump(content, f)


class SnapState(str, Enum):
    """Desired installation state for a store snap."""

    PRESENT = "present"
    ABSENT = "absent"
    LATEST = "latest"


class SnapManagementError(snap_lib.Error):
    """Raised when snap management or manifest handling fails."""


def _validate_snap_name(value: str) -> str:
    """Reject names snapd cannot address (empty, blank, or multi-segment)."""
    if not re.match(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$", value):
        raise ValueError(f"Invalid snap name: {value}")
    return value


SnapName = Annotated[str, AfterValidator(_validate_snap_name)]


class SnapFileArgument(BaseModel):
    """Structure to install a snap by file.

    Attributes:
        install_type (str): literal string defining this type
        name (str): The name of the snap after installed
        filename (Path): Path to the snap to locally install
        classic (bool): If it should be installed as a classic snap
        dangerous (bool): If it should be installed as a dangerous snap
        devmode (bool): If it should be installed as with dev mode enabled
    """

    install_type: Literal["file"] = Field("file", alias="install-type", exclude=True)
    name: SnapName = Field(exclude=True)
    filename: Optional[Path] = None
    classic: Optional[bool] = None
    devmode: Optional[bool] = None
    dangerous: Optional[bool] = None


class SnapStoreArgument(BaseModel):
    """Structure to install a snap by snapstore.

    Attributes:
        install_type (str): literal string defining this type
        name (str): The name of the snap to reconcile
        state (SnapState): a `SnapState` to reconcile to.
        classic (bool): If it should be installed as a classic snap
        channel (str): the channel to install from
        revision (str): the revision of the snap to install
        devmode (bool): rejected, store installs cannot use devmode
        cohort (str): rejected, cohorts are not supported
    """

    install_type: Literal["store"] = Field("store", alias="install-type", exclude=True)
    name: SnapName = Field(exclude=True)
    classic: Optional[bool] = None
    devmode: Optional[bool] = None
    state: Optional[SnapState] = Field(default=SnapState.PRESENT)
    channel: Optional[str] = None
    cohort: Optional[str] = None
    revision: Optional[str] = None

    @field_validator("revision", mode="before")
    def _validate_revision(cls, value: Union[str, int, None]) -> Optional[str]:
        """Validate the revision is a valid snap revision.

        Arguments:
            value: (str): The revision to validate

        Returns:
            str: The validated revision

        Raises:
            ValueError: If the revision isn't an integer
        """
        if isinstance(value, int):
            return str(value)
        if value and not re.match(r"^\d+$", value):
            raise ValueError(f"Revision is not an integer: {value}")
        return value

    def __str__(self):
        """Represent the snap store argument as a string.

        Returns:
            str: The string representation
        """
        _type = type(self).__name__
        state = self.state.value if self.state else None
        return f"<{_type}: {self.name}-{self.revision}.{self.channel} -- {state}>"


SnapArgument = Annotated[
    Union[SnapFileArgument, SnapStoreArgument], Field(discriminator="install_type")
]


def _local_arch() -> str:
    """Retrieve the local architecture.

    Returns:
        str: The architecture of this machine
    """
    dpkg_arch = ["dpkg", "--print-architecture"]
    return subprocess.check_output(dpkg_arch).decode("UTF-8").strip()


def _default_snap_installation() -> Path:
    """Return the default snap_installation manifest.

    Returns:
        path to the default snap_installation manifest
    """
    return Path("templates/snap_installation.yaml")


def _overridden_snap_installation() -> Path:
    """Return the overridden snap_installation manifest.

    Returns:
        path to the overridden snap_installation manifest
    """
    return Path("./snap-installation/resource/snap_installation.yaml")


def _normalize_paths(snap_installation):
    """Normalize the paths in the snap_installation manifest.

    Arguments:
        snap_installation: The path to the snap_installation manifest
    """
    snap_installation = snap_installation.resolve()
    content, updated = _yaml_read(snap_installation), False
    for arch, snaps in content.items():
        for idx, snap in enumerate(snaps):
            if snap.get("filename"):
                resolved = (snap_installation.parent / snap["filename"]).resolve()
                log.info("Resolving snap filename: %s to %s", snap["filename"], resolved)
                content[arch][idx]["filename"] = str(resolved)
                updated = True
    if updated:
        _yaml_write(snap_installation, content)


def _select_snap_installation(resource: CharmResource) -> Path:
    """Select the snap_installation manifest.

    Arguments:
        resource: The charm resource

    Returns:
        path: The path to the snap_installation manifest

    Raises:
        SnapManagementError: when the management issue cannot be resolved
    """
    if not SUPPORT_SNAP_INSTALLATION_OVERRIDE:
        log.error("Unavailable feature: overriding 'snap-installation' resource.")
        return _default_snap_installation()

    if not (resource_path := resource.fetch()).exists():
        log.error("Something went wrong when claiming 'snap-installation' resource.")
        return _default_snap_installation()

    resource_size = resource_path.stat().st_size
    log.info("Resource path size: %d bytes", resource_size)
    unpack_path = _overridden_snap_installation().parent
    shutil.rmtree(unpack_path, ignore_errors=True)
    if resource_size == 0:
        log.info("Resource size is zero bytes. Use the charm defined snap installation script")
        return _default_snap_installation()

    # Unpack the snap-installation resource
    unpack_path.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(resource_path, "r:gz") as tar:
            for member in tar.getmembers():
                if member.name.endswith("snap_installation.yaml"):
                    log.info("Found snap_installation manifest")
                    tar.extract(member, path=unpack_path)
                    snap_installation = unpack_path / member.name
                    _normalize_paths(snap_installation)
                    return snap_installation
                if member.name.endswith(".snap"):
                    log.info("Found snap_installation snap: %s", member.name)
                    tar.extract(member, path=unpack_path)
                    arch = _local_arch()
                    manifest = {
                        arch: [
                            {
                                "install-type": "file",
                                "name": "k8s",
                                "filename": str(unpack_path / member.name),
                                "classic": True,
                                "dangerous": True,
                            }
                        ]
                    }
                    snap_installation = unpack_path / "snap_installation.yaml"
                    _yaml_write(snap_installation, manifest)
                    return snap_installation
    except tarfile.TarError as e:
        log.error("Failed to extract 'snap-installation:'")
        raise SnapManagementError("Invalid snap-installation resource") from e

    log.error("Failed to find a snap file in snap_installation resource")
    raise SnapManagementError("Failed to find snap_installation manifest")


def _parse_management_arguments(resource: CharmResource) -> List[SnapArgument]:
    """Parse snap management arguments.

    Arguments:
        resource: The charm resource containing the snap installation manifest

    Raises:
        SnapManagementError: when the management issue cannot be resolved

    Returns:
        Parsed arguments list for the specific host architecture
    """
    revision = _select_snap_installation(resource)
    if not revision.exists():
        raise SnapManagementError(f"Failed to find file={revision}")
    try:
        body = _yaml_read(revision)
    except yaml.YAMLError as e:
        log.error("Failed to load file=%s, %s", revision, e)
        raise SnapManagementError(f"Failed to load file={revision}")

    arch = _local_arch()

    if not (isinstance(body, dict) and (arch_spec := body.get(arch))):
        log.warning("Failed to find revision for arch=%s", arch)
        raise SnapManagementError(f"Failed to find revision for arch={arch}")

    try:
        adapter = TypeAdapter(List[SnapArgument])
        args = adapter.validate_python(arch_spec)
    except ValidationError as e:
        log.warning("Failed to validate args=%s (%s)", arch_spec, e)
        raise SnapManagementError("Failed to validate snap args")

    return args


def _installed_snap(name: str) -> Optional[snap_lib.InstalledInfo]:
    """Return installed snap info, or None if not installed."""
    try:
        return snap_lib.list_one(name)
    except snap_lib.NotInstalledError:
        return None


def _install_local(
    filename: Path,
    classic: bool = False,
    devmode: bool = False,
    dangerous: bool = False,
) -> None:
    """Install a local snap file."""
    cmd = ["/usr/bin/snap", "install"]
    if classic:
        cmd.append("--classic")
    if devmode:
        cmd.append("--devmode")
    if dangerous:
        cmd.append("--dangerous")
    cmd += ["--", str(filename)]
    try:
        subprocess.run(cmd, check=True, text=True, capture_output=True, timeout=600)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
        detail = (
            e.stderr.strip() if isinstance(e, subprocess.CalledProcessError) and e.stderr else e
        )
        raise SnapManagementError(f"Could not install snap {filename}: {detail}") from e


def _ensure_store_snap(
    args: SnapStoreArgument, installed: Optional[snap_lib.InstalledInfo]
) -> None:
    """Reconcile a store-backed snap against its manifest arguments."""
    if args.devmode or args.cohort:
        raise SnapManagementError(f"Unsupported store snap options for {args.name}")
    if args.state == SnapState.ABSENT:
        snap_lib.remove(args.name)
        return
    log.info("Ensuring args=%s current=%s", str(args), str(installed))
    # Preserve classic confinement when a manifest omits it for an already-classic snap.
    classic = args.classic if args.classic is not None else bool(installed and installed.classic)
    changed = snap_lib.ensure_installed(
        args.name,
        channel=args.channel,
        revision=args.revision,
        classic=classic,
        update=args.state == SnapState.LATEST,
    )
    if changed:
        # Holds persist across refreshes, so skipping hold() when snapd reports
        # no change (e.g. a channel switch with no pending revision) is safe.
        snap_lib.hold(args.name)


def management(charm: K8sCharmProtocol, remove: bool = False) -> None:
    """Manage snap installations on this machine.

    Arguments:
        charm: The charm instance
        remove: Whether to remove the snaps instead of installing/updating them

    Raises:
        SnapManagementError: when the management issue cannot be resolved
        charmlibs.snap.Error: when a snapd operation fails
    """
    for args in _parse_management_arguments(charm.snap_installation_resource):
        if remove:
            snap_lib.remove(args.name)
            continue
        installed = _installed_snap(args.name)
        if block_refresh(installed, args, charm.upgrade.upgrade_granted):
            continue
        if isinstance(args, SnapFileArgument):
            if args.filename is None:
                raise SnapManagementError(f"Missing filename for snap {args.name}")
            if installed is None or installed.revision != "x1":
                # Preserve classic confinement when a manifest omits it for an
                # already-classic snap, mirroring the store path.
                classic = (
                    args.classic
                    if args.classic is not None
                    else bool(installed and installed.classic)
                )
                _install_local(
                    filename=args.filename,
                    classic=classic,
                    devmode=bool(args.devmode),
                    dangerous=bool(args.dangerous),
                )
        elif isinstance(args, SnapStoreArgument):
            _ensure_store_snap(args, installed)
        else:
            raise SnapManagementError(f"Unsupported snap argument: {args}")


def block_refresh(
    installed: Optional[snap_lib.InstalledInfo],
    args: SnapArgument,
    upgrade_granted: bool = False,
) -> bool:
    """Block snap refreshes if the snap is in a specific state.

    Arguments:
        installed: The currently installed snap info, or None if not installed
        args: The snap arguments
        upgrade_granted: If the upgrade is granted

    Returns:
        bool: True if the snap should be blocked from refreshing
    """
    if installed is None:
        log.info("Allowing %s snap installation", args.name)
        return False
    if _overridden_snap_installation().exists():
        log.info("Allowing %s snap refresh due to snap installation override", args.name)
        return False
    if upgrade_granted:
        log.info("Allowing %s snap refresh due to upgrade-granted", args.name)
        return False
    if isinstance(args, SnapStoreArgument) and args.revision:
        if block := installed.revision != args.revision:
            log.info("Blocking %s snap refresh to revision=%s", args.name, args.revision)
        else:
            log.info("Allowing %s snap refresh to same revision", args.name)
        return block
    if isinstance(args, SnapStoreArgument):
        if block := installed.tracking != args.channel:
            log.info(
                "Blocking %s snap refresh to channel=%s", args.name, args.channel or "unspecified"
            )
        else:
            log.info("Allowing %s snap refresh to same channel (%s)", args.name, args.channel)
        return block
    log.info("Blocking %s snap refresh", args.name)
    return True


def version(snap: str) -> Tuple[Optional[str], bool]:
    """Retrieve the version of the installed snap package.

    Arguments:
        snap: (str): Name of the snap

    Returns:
        Optional[str]: The version of the installed snap package, or None if
        not available.
    """
    overridden = _overridden_snap_installation().exists()
    try:
        result = subprocess.check_output(["/usr/bin/snap", "list", snap])
    except subprocess.CalledProcessError:
        return None, overridden

    output = result.decode().strip()
    match = re.search(r"(\d+\.\d+(?:\.\d+)?)", output)
    if match:
        return match.group(), overridden

    log.info("Snap k8s not found or no version available.")
    return None, overridden
