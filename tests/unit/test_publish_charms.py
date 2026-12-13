# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for .github/workflows/publish-charms.py."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[2] / ".github/workflows/publish-charms.py"


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("publish_charms", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish_charms = _load_module()


def _proc(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["cmd"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def test_inject_version_adds_missing_and_preserves_existing(tmp_path: Path):
    """inject_version writes version only when missing from the .charm archive."""
    missing_ver = tmp_path / "k8s_ubuntu@24.04-amd64.charm"
    with zipfile.ZipFile(missing_ver, "w") as zf:
        zf.writestr("metadata.yaml", "name: k8s\n")

    existing_ver = tmp_path / "k8s_ubuntu@26.04-amd64.charm"
    with zipfile.ZipFile(existing_ver, "w") as zf:
        zf.writestr("version", "already0\n")

    publish_charms.inject_version([missing_ver, existing_ver], "deadbeef")

    with zipfile.ZipFile(missing_ver, "r") as zf:
        assert zf.read("version").decode() == "deadbeef\n"
    with zipfile.ZipFile(existing_ver, "r") as zf:
        assert zf.read("version").decode() == "already0\n"


def test_upload_charms_retries_remote_disconnected_and_writes_manifest(tmp_path: Path):
    """Transient upload failures retry with backoff and upload without --release."""
    charm_a = tmp_path / "k8s_ubuntu@24.04-amd64.charm"
    charm_b = tmp_path / "k8s_ubuntu@26.04-amd64.charm"
    charm_a.write_bytes(b"a")
    charm_b.write_bytes(b"b")
    manifest = tmp_path / "manifest.json"

    calls: list[list[str]] = []
    sleeps: list[float] = []
    responses = iter(
        [
            _proc(0, stdout='{"revision": 2101}\n'),
            _proc(1, stderr="('Connection aborted.', RemoteDisconnected('closed'))"),
            _proc(0, stdout='{"revision": 2102}\n'),
        ]
    )

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return next(responses)

    uploaded = publish_charms.upload_charms(
        "k8s",
        "k8s",
        [charm_a, charm_b],
        manifest,
        attempts=3,
        base_delay=1.5,
        runner=fake_run,
        sleeper=sleeps.append,
    )

    assert [item.revision for item in uploaded] == [2101, 2102]
    assert sleeps == [1.5]
    assert all("--release" not in cmd for cmd in calls)
    saved = json.loads(manifest.read_text(encoding="utf-8"))
    assert saved == [
        {"charm": "k8s", "tag_prefix": "k8s", "revision": 2101, "file": charm_a.name},
        {"charm": "k8s", "tag_prefix": "k8s", "revision": 2102, "file": charm_b.name},
    ]


def test_upload_charms_exhausted_retries_writes_no_manifest(tmp_path: Path):
    """Exhausted upload retries raise and leave no partial manifest behind."""
    charm_a = tmp_path / "k8s_ubuntu@24.04-amd64.charm"
    charm_a.write_bytes(b"a")
    manifest = tmp_path / "manifest.json"
    sleeps: list[float] = []

    def always_fail(cmd, **_kwargs):
        return _proc(1, stderr="RemoteDisconnected")

    with pytest.raises(subprocess.CalledProcessError):
        publish_charms.upload_charms(
            "k8s",
            "k8s",
            [charm_a],
            manifest,
            attempts=3,
            base_delay=2.0,
            runner=always_fail,
            sleeper=sleeps.append,
        )

    assert sleeps == [2.0, 4.0]
    assert not manifest.exists()


def test_release_charms_refuses_split_manifest_missing_worker(tmp_path: Path):
    """Barrier release refuses to run if a required charm manifest is missing."""
    (tmp_path / "k8s-amd64.json").write_text(
        json.dumps([{"charm": "k8s", "tag_prefix": "k8s", "revision": 2101, "file": "a.charm"}]),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="missing manifests for k8s-worker"):
        publish_charms.release_charms(
            tmp_path,
            "1.35/beta",
            "deadbeef1234",
            resources=["snap-installation"],
            required_charms=["k8s", "k8s-worker"],
        )


def test_release_charms_releases_all_with_resources_and_idempotent_tags(tmp_path: Path):
    """Barrier release resolves resources once per charm, retries, and skips existing tags."""
    (tmp_path / "k8s-amd64.json").write_text(
        json.dumps([{"charm": "k8s", "tag_prefix": "k8s", "revision": 2101, "file": "a.charm"}]),
        encoding="utf-8",
    )
    (tmp_path / "k8s-worker-amd64.json").write_text(
        json.dumps(
            [
                {
                    "charm": "k8s-worker",
                    "tag_prefix": "k8s-worker",
                    "revision": 2099,
                    "file": "b.charm",
                }
            ]
        ),
        encoding="utf-8",
    )

    calls: list[list[str]] = []
    release_failures_left = {"k8s": 1}

    def fake_run(cmd, **_kwargs):
        cmd_list = list(cmd)
        calls.append(cmd_list)
        if cmd_list[:2] == ["charmcraft", "resource-revisions"]:
            rev = "2" if cmd_list[2] == "k8s" else "6"
            return _proc(
                0, stdout=f"Revision    Created at    Size\n{rev}           2026-01-01    0B\n"
            )
        if cmd_list[:2] == ["charmcraft", "release"]:
            charm = cmd_list[2]
            if release_failures_left.get(charm, 0) > 0:
                release_failures_left[charm] -= 1
                return _proc(1, stderr="transient 502")
            return _proc(0)
        if cmd_list[:3] == ["gh", "release", "view"]:
            # Simulate k8s-rev2101 already created, k8s-worker-rev2099 not yet created.
            return _proc(0 if cmd_list[3] == "k8s-rev2101" else 1)
        if cmd_list[:3] == ["gh", "release", "create"]:
            return _proc(0)
        raise AssertionError(f"Unexpected command: {cmd_list}")

    released = publish_charms.release_charms(
        tmp_path,
        "1.35/beta",
        "deadbeef1234",
        resources=["snap-installation"],
        required_charms=["k8s", "k8s-worker"],
        attempts=3,
        base_delay=0.1,
        runner=fake_run,
        sleeper=lambda _: None,
    )

    assert [(e.charm, e.revision) for e in released] == [("k8s", 2101), ("k8s-worker", 2099)]
    release_cmds = [c for c in calls if c[:2] == ["charmcraft", "release"]]
    assert release_cmds == [
        [
            "charmcraft",
            "release",
            "k8s",
            "--revision",
            "2101",
            "--channel",
            "1.35/beta",
            "--resource",
            "snap-installation:2",
        ],
        [
            "charmcraft",
            "release",
            "k8s",
            "--revision",
            "2101",
            "--channel",
            "1.35/beta",
            "--resource",
            "snap-installation:2",
        ],
        [
            "charmcraft",
            "release",
            "k8s-worker",
            "--revision",
            "2099",
            "--channel",
            "1.35/beta",
            "--resource",
            "snap-installation:6",
        ],
    ]
    create_cmds = [c for c in calls if c[:3] == ["gh", "release", "create"]]
    assert len(create_cmds) == 1
    assert create_cmds[0][3] == "k8s-worker-rev2099"
