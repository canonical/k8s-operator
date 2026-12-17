# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

# Learn more about testing at: https://juju.is/docs/sdk/testing

# pylint: disable=duplicate-code,missing-function-docstring
"""Unit tests snap module."""

import gzip
import io
import subprocess
import tarfile
from pathlib import Path
from textwrap import dedent
from unittest import mock

import pytest
import snap
from pydantic import ValidationError


@pytest.fixture
def missing_snap_installation():
    """Test missing default snap-installation."""
    with mock.patch("snap._default_snap_installation") as mocked:
        mock_path = mocked.return_value
        mock_path.exists.return_value = False
        yield mocked
    mocked.assert_called_once_with()


@pytest.fixture
def snap_installation():
    """Test missing default snap-installation."""
    with mock.patch("snap._default_snap_installation") as mocked:
        mock_path = mocked.return_value
        mock_path.exists.return_value = True
        mock_stream = mock_path.open.return_value.__enter__
        yield mock_stream
    mocked.assert_called_once_with()


@pytest.fixture(autouse=True)
def resource_snap_installation(tmp_path):
    """Add snap-installation resource."""
    with mock.patch("snap._overridden_snap_installation") as mocked:
        mock_path = Path(tmp_path) / "snap_installation.yaml"
        mocked.return_value = mock_path
        yield mock_path


@pytest.fixture()
def block_refresh():
    """Block snap refresh."""
    with mock.patch("snap.block_refresh") as mocked:
        mocked.return_value = False
        yield mocked


def _installed_info(
    revision: str = "1234", tracking: str = "latest/edge", classic: bool = True
) -> snap.snap_lib.InstalledInfo:
    return snap.snap_lib.InstalledInfo(
        name="k8s",
        classic=classic,
        tracking=tracking,
        revision=revision,
        version="1.32.0",
        hold=None,
    )


@pytest.mark.parametrize(
    "installed, args",
    [
        (
            _installed_info(revision="1234", tracking=""),
            snap.SnapStoreArgument(name="k8s", revision="5678"),
        ),
        (
            _installed_info(revision="1234", tracking="edge"),
            snap.SnapStoreArgument(name="k8s", channel="beta"),
        ),
        (
            _installed_info(revision="1234", tracking=""),
            snap.SnapFileArgument(name="k8s", filename=Path("k8s_1234.snap")),
        ),
    ],
    ids=[
        "installed & store-by-revision",
        "installed & store-by-channel",
        "installed & file-without-override",
    ],
)
def test_block_refresh(installed, args, caplog):
    """Test block refresh."""
    caplog.set_level(0)
    assert snap.block_refresh(installed, args)
    assert "Blocking k8s snap refresh" in caplog.text


@pytest.mark.parametrize(
    "installed, args, overridden, upgrade_granted",
    [
        (None, snap.SnapStoreArgument(name="k8s", channel="edge"), False, False),
        (
            _installed_info(revision="1234", tracking=""),
            snap.SnapStoreArgument(name="k8s", revision="1234"),
            False,
            False,
        ),
        (
            _installed_info(revision="1234", tracking="edge"),
            snap.SnapStoreArgument(name="k8s", channel="edge"),
            False,
            False,
        ),
        (
            _installed_info(revision="1234", tracking="stable"),
            snap.SnapStoreArgument(name="k8s", channel="edge"),
            True,
            False,
        ),
        (
            _installed_info(revision="1234", tracking="stable"),
            snap.SnapStoreArgument(name="k8s", revision="5678"),
            False,
            True,
        ),
    ],
    ids=[
        "not installed yet",
        "installed & store-by-same-revision",
        "installed & store-by-same-channel",
        "installed & override",
        "installed & upgrade-granted",
    ],
)
def test_not_block_refresh(
    installed, args, overridden, upgrade_granted, caplog, resource_snap_installation
):
    """Test block refresh."""
    caplog.set_level(0)
    if overridden:
        resource_snap_installation.write_text(
            "amd64:\n- install-type: store\n  name: k8s\n  channel: edge"
        )
    assert not snap.block_refresh(installed, args, upgrade_granted=upgrade_granted)
    assert "Allowing k8s snap" in caplog.text


@pytest.mark.usefixtures("missing_snap_installation")
def test_parse_no_file(harness):
    """Test no file exists."""
    with pytest.raises(snap.SnapManagementError):
        snap._parse_management_arguments(harness.charm.snap_installation_resource)


def test_parse_invalid_file(snap_installation, harness):
    """Test file is invalid."""
    snap_installation.return_value = io.BytesIO(b"example: =")
    with pytest.raises(snap.SnapManagementError):
        snap._parse_management_arguments(harness.charm.snap_installation_resource)


@mock.patch("subprocess.check_output")
def test_parse_invalid_arch(mock_checkoutput, snap_installation, harness):
    """Test file has invalid arch."""
    snap_installation.return_value = io.BytesIO(b"{}")
    mock_checkoutput().decode.return_value = "amd64"
    with pytest.raises(snap.SnapManagementError):
        snap._parse_management_arguments(harness.charm.snap_installation_resource)


@mock.patch("subprocess.check_output")
def test_parse_validation_error(mock_checkoutput, snap_installation, harness):
    """Test file cannot be parsed."""
    snap_installation.return_value = io.BytesIO(b"amd64:\n- {}")
    mock_checkoutput().decode.return_value = "amd64"
    with pytest.raises(snap.SnapManagementError):
        snap._parse_management_arguments(harness.charm.snap_installation_resource)


def _create_gzip_tar_string(file_data_dict):
    """Create a gzip-compressed tar archive and return it as a base64-encoded string.

    Args:
        file_data_dict: Dictionary where keys are filenames and values are file content as strings.

    Returns:
        Gzipped tar archive content as a base64-encoded string.
    """
    # Create a BytesIO buffer for the tar file
    tar_buffer = io.BytesIO()

    # Open a tarfile in the buffer
    with tarfile.open(fileobj=tar_buffer, mode="w") as tar:
        for filename, file_content in file_data_dict.items():
            # Create a BytesIO buffer for each file's content
            file_buffer = io.BytesIO(file_content.encode("utf-8"))

            # Create a tarinfo object with details of the file
            tarinfo = tarfile.TarInfo(name=filename)
            tarinfo.size = len(file_content)

            # Add the file content to the tar archive
            tar.addfile(tarinfo, file_buffer)

    # Get the tar content from the buffer
    tar_content = tar_buffer.getvalue()

    # Compress the tar content with gzip
    gzip_buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=gzip_buffer, mode="wb") as gz:
        gz.write(tar_content)

    # Get the gzipped tar content
    return gzip_buffer.getvalue()


@mock.patch("snap.SUPPORT_SNAP_INSTALLATION_OVERRIDE", True)
def test_resource_supplied_installation_by_channel(harness):
    """Test resource installs by store channel."""
    arch = snap._local_arch()
    yaml_data = f"{arch}:\n- install-type: store\n  name: k8s\n  channel: edge"
    file_data = {"./snap_installation.yaml": yaml_data}
    harness.add_resource("snap-installation", _create_gzip_tar_string(file_data))
    args = snap._parse_management_arguments(harness.charm.snap_installation_resource)
    assert len(args) == 1
    assert isinstance(args[0], snap.SnapStoreArgument)
    assert args[0].channel == "edge"
    assert args[0].name == "k8s"
    assert args[0].install_type == "store"


@mock.patch("snap.SUPPORT_SNAP_INSTALLATION_OVERRIDE", True)
def test_resource_supplied_installation_by_filename(harness, resource_snap_installation):
    """Test resource installs by included filename."""
    arch = snap._local_arch()
    yaml_data = dedent(
        f"""
        {arch}:
        - install-type: file
          name: k8s
          filename: ./k8s_xxxx.snap
          dangerous: true
          classic: true
         """
    ).strip()
    file_data = {"./snap_installation.yaml": yaml_data, "./k8s_xxxx.snap": ""}
    harness.add_resource("snap-installation", _create_gzip_tar_string(file_data))
    args = snap._parse_management_arguments(harness.charm.snap_installation_resource)
    assert len(args) == 1
    assert isinstance(args[0], snap.SnapFileArgument)
    assert args[0].install_type == "file"
    assert args[0].name == "k8s"
    assert args[0].filename == resource_snap_installation.parent / "k8s_xxxx.snap"
    assert args[0].dangerous
    assert args[0].classic


@mock.patch("snap.SUPPORT_SNAP_INSTALLATION_OVERRIDE", True)
def test_resource_supplied_snap(harness, resource_snap_installation):
    """Test resource installs by snap only."""
    file_data = {"./k8s_xxxx.snap": ""}
    harness.add_resource("snap-installation", _create_gzip_tar_string(file_data))
    args = snap._parse_management_arguments(harness.charm.snap_installation_resource)
    assert len(args) == 1
    assert isinstance(args[0], snap.SnapFileArgument)
    assert args[0].name == "k8s"
    assert args[0].install_type == "file"
    assert args[0].filename == resource_snap_installation.parent / "k8s_xxxx.snap"
    assert args[0].dangerous
    assert args[0].classic


@mock.patch("subprocess.check_output")
def test_parse_valid_store(mock_checkoutput, snap_installation, harness):
    """Test file parses as store content."""
    content = b"""
amd64:
- install-type: store
  name: k8s
  channel: edge
"""
    snap_installation.return_value = io.BytesIO(content)
    mock_checkoutput().decode.return_value = "amd64"
    args = snap._parse_management_arguments(harness.charm.snap_installation_resource)
    assert args == [
        snap.SnapStoreArgument(name="k8s", channel="edge"),
    ]


@mock.patch("subprocess.check_output")
def test_parse_valid_file(mock_checkoutput, snap_installation, harness):
    """Test file parses as file content."""
    content = b"""
amd64:
- install-type: file
  name: k8s
  filename: path/to/thing
"""
    snap_installation.return_value = io.BytesIO(content)
    mock_checkoutput().decode.return_value = "amd64"
    args = snap._parse_management_arguments(harness.charm.snap_installation_resource)
    assert args == [
        snap.SnapFileArgument(name="k8s", filename=Path("path/to/thing")),
    ]


@pytest.mark.usefixtures("block_refresh")
@mock.patch("snap._parse_management_arguments")
@mock.patch("snap._install_local")
@mock.patch("snap.snap_lib.ensure_installed")
@mock.patch("snap.snap_lib.list_one")
@pytest.mark.parametrize("revision", [None, "123", "x1"])
def test_management_installs_local(
    list_one, ensure_installed, install_local, args, revision, harness
):
    """Test installer uses local installer unless local revision x1 is already installed."""
    if revision is None:
        list_one.side_effect = snap.snap_lib.NotInstalledError(
            "snap not installed", kind="snap-not-found", value="k8s"
        )
    else:
        list_one.return_value = _installed_info(revision=revision)
    args.return_value = [
        snap.SnapFileArgument(
            name="k8s", filename=Path("path/to/thing"), classic=True, dangerous=True
        )
    ]
    snap.management(harness.charm)
    ensure_installed.assert_not_called()
    if revision == "x1":
        install_local.assert_not_called()
    else:
        install_local.assert_called_once_with(
            filename=Path("path/to/thing"), classic=True, devmode=False, dangerous=True
        )


@mock.patch("snap.subprocess.run")
def test_install_local(run):
    """Test local snap install passes flags and wraps subprocess failures."""
    snap._install_local(Path("k8s.snap"), classic=True, dangerous=True)
    run.assert_called_once_with(
        ["/usr/bin/snap", "install", "--classic", "--dangerous", "--", "k8s.snap"],
        check=True,
        text=True,
        capture_output=True,
        timeout=600,
    )

    run.side_effect = subprocess.CalledProcessError(1, ["snap"], stderr="bad snap")
    with pytest.raises(snap.snap_lib.Error, match="bad snap"):
        snap._install_local(Path("k8s.snap"))


@mock.patch("snap.subprocess.run")
def test_install_local_timeout(run):
    """A wedged snapd install times out and is wrapped as a management error."""
    run.side_effect = subprocess.TimeoutExpired(cmd=["/usr/bin/snap", "install"], timeout=600)
    with pytest.raises(snap.SnapManagementError):
        snap._install_local(Path("k8s.snap"))


@mock.patch("snap.subprocess.run")
def test_install_local_oserror(run):
    """An OSError from the snap CLI is wrapped as a management error."""
    run.side_effect = OSError("snapd socket missing")
    with pytest.raises(snap.SnapManagementError):
        snap._install_local(Path("k8s.snap"))


@pytest.mark.parametrize(
    "name", ["", "bad/name", "-k8s", "k8s-"], ids=["empty", "multi-segment", "leading", "trailing"]
)
@pytest.mark.parametrize("model", [snap.SnapFileArgument, snap.SnapStoreArgument])
def test_invalid_snap_name_rejected(model, name):
    """Names snapd cannot address fail manifest validation instead of the hook."""
    with pytest.raises(ValidationError):
        model(name=name)


@mock.patch("snap.snap_lib.ensure_installed")
@mock.patch("snap.snap_lib.remove")
def test_ensure_store_snap_absent_removes(remove, ensure_installed):
    """An absent desired state removes the snap without touching the store."""
    snap._ensure_store_snap(snap.SnapStoreArgument(name="k8s", state="absent"), None)
    remove.assert_called_once_with("k8s")
    ensure_installed.assert_not_called()


@pytest.mark.parametrize(
    "kwargs", [{"devmode": True}, {"cohort": "abc"}], ids=["devmode", "cohort"]
)
def test_ensure_store_snap_rejects_unsupported_options(kwargs):
    """Store manifests asking for devmode or cohort fail with a management error."""
    with pytest.raises(snap.SnapManagementError):
        snap._ensure_store_snap(snap.SnapStoreArgument(name="k8s", **kwargs), None)


@pytest.mark.usefixtures("block_refresh")
@mock.patch("snap._parse_management_arguments")
@mock.patch("snap._install_local")
@mock.patch("snap.snap_lib.list_one")
def test_management_file_without_filename(list_one, install_local, args, harness):
    """A file install without a filename fails with a management error."""
    args.return_value = [snap.SnapFileArgument(name="k8s", filename=None)]
    list_one.return_value = None
    with pytest.raises(snap.SnapManagementError, match="Missing filename"):
        snap.management(harness.charm)
    install_local.assert_not_called()


@pytest.mark.usefixtures("block_refresh")
@mock.patch("snap._parse_management_arguments")
@mock.patch("snap._install_local")
@mock.patch("snap.snap_lib.list_one")
@pytest.mark.parametrize(
    "classic, installed, expected",
    [
        (None, None, False),
        (None, _installed_info(revision="123", classic=True), True),
        (False, _installed_info(revision="123", classic=True), False),
    ],
    ids=["not-installed", "preserved", "explicit-off"],
)
def test_management_local_preserves_classic(
    list_one, install_local, args, classic, installed, expected, harness
):
    """A local reinstall keeps classic confinement when the manifest omits it."""
    if installed is None:
        list_one.side_effect = snap.snap_lib.NotInstalledError(
            "snap not installed", kind="snap-not-found", value="k8s"
        )
    else:
        list_one.return_value = installed
    manifest = {"name": "k8s", "filename": Path("k8s.snap")}
    if classic is not None:
        manifest["classic"] = classic
    args.return_value = [snap.SnapFileArgument(**manifest)]
    snap.management(harness.charm)
    install_local.assert_called_once()
    assert install_local.call_args.kwargs["classic"] is expected


@pytest.mark.usefixtures("block_refresh")
@mock.patch("snap._parse_management_arguments")
@mock.patch("snap._install_local")
@mock.patch("snap.snap_lib.hold")
@mock.patch("snap.snap_lib.ensure_installed")
@mock.patch("snap.snap_lib.list_one")
@pytest.mark.parametrize(
    "installed, changed, expected_classic",
    [
        (None, True, False),
        (_installed_info(revision="123", classic=False), True, False),
        (_installed_info(revision="123", classic=True), False, True),
    ],
)
def test_management_installs_store_from_channel(
    list_one,
    ensure_installed,
    hold,
    install_local,
    args,
    installed,
    changed,
    expected_classic,
    harness,
):
    """Test installer uses store installer and preserves classic confinement on refresh."""
    if installed is None:
        list_one.side_effect = snap.snap_lib.NotInstalledError(
            "snap not installed", kind="snap-not-found", value="k8s"
        )
    else:
        list_one.return_value = installed
    ensure_installed.return_value = changed
    args.return_value = [snap.SnapStoreArgument(name="k8s", channel="edge")]
    snap.management(harness.charm)
    install_local.assert_not_called()
    ensure_installed.assert_called_once_with(
        "k8s", channel="edge", revision=None, classic=expected_classic, update=False
    )
    if changed:
        hold.assert_called_once_with("k8s")
    else:
        hold.assert_not_called()


@pytest.mark.usefixtures("block_refresh")
@mock.patch("snap._parse_management_arguments")
@mock.patch("snap._install_local")
@mock.patch("snap.snap_lib.hold")
@mock.patch("snap.snap_lib.ensure_installed", return_value=True)
@mock.patch("snap.snap_lib.list_one")
@pytest.mark.parametrize("revision", [None, "456", "123"])
def test_management_installs_store_from_revision(
    list_one, ensure_installed, hold, install_local, args, revision, harness
):
    """Test installer uses store installer."""
    if revision is None:
        list_one.side_effect = snap.snap_lib.NotInstalledError(
            "snap not installed", kind="snap-not-found", value="k8s"
        )
    else:
        list_one.return_value = _installed_info(revision=revision, classic=False)
    args.return_value = [snap.SnapStoreArgument(name="k8s", revision=123)]
    snap.management(harness.charm)
    install_local.assert_not_called()
    ensure_installed.assert_called_once_with(
        "k8s", channel=None, revision="123", classic=False, update=False
    )
    hold.assert_called_once_with("k8s")


@mock.patch("snap._parse_management_arguments")
@mock.patch("snap.snap_lib.remove")
@mock.patch("snap.snap_lib.list_one")
def test_management_removes_snap(list_one, remove, args, harness):
    """Test management removes snaps when remove=True."""
    args.return_value = [snap.SnapStoreArgument(name="k8s", channel="edge")]
    snap.management(harness.charm, remove=True)
    remove.assert_called_once_with("k8s")
    list_one.assert_not_called()


@mock.patch("subprocess.check_output")
def test_version(check_output):
    """Test snap list returns the correct version."""
    check_output.return_value = b""
    assert snap.version(snap="k8s") == (None, False)

    check_output.return_value = """
Name  Version    Rev    Tracking       Publisher   Notes
k8s   1.30.0     1234   latest/stable  canonical✓
""".encode()
    assert snap.version(snap="k8s") == ("1.30.0", False)

    check_output.side_effect = subprocess.CalledProcessError(-1, [], None, None)
    assert snap.version(snap="k8s") == (None, False)
