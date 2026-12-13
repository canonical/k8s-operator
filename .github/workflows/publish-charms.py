#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Two-phase Charmhub upload and barrier release helper for publish-charms.yaml."""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
import time
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Sequence

logging.basicConfig(format="%(levelname)-8s: %(message)s", level=logging.INFO)
log = logging.getLogger("publish-charms")

DEFAULT_ATTEMPTS = 5
DEFAULT_BASE_DELAY = 2.0


@dataclass(frozen=True)
class UploadedCharm:
    """Uploaded charm revision metadata written between upload and release phases."""

    charm: str
    tag_prefix: str
    revision: int
    file: str


def run_with_retry(
    cmd: Sequence[str],
    *,
    attempts: int = DEFAULT_ATTEMPTS,
    base_delay: float = DEFAULT_BASE_DELAY,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleeper: Callable[[float], None] = time.sleep,
) -> subprocess.CompletedProcess[str]:
    """Run a command with exponential backoff on non-zero exit."""
    if attempts < 1:
        raise ValueError(f"attempts must be >= 1, got {attempts}")

    last_error: subprocess.CalledProcessError | None = None
    for attempt in range(1, attempts + 1):
        proc = runner(cmd, capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return proc
        last_error = subprocess.CalledProcessError(
            proc.returncode, cmd, output=proc.stdout, stderr=proc.stderr
        )
        log.warning(
            "Command failed (attempt %d/%d, rc=%d): %s\nstdout: %s\nstderr: %s",
            attempt,
            attempts,
            proc.returncode,
            " ".join(cmd),
            proc.stdout.strip(),
            proc.stderr.strip(),
        )
        if attempt < attempts:
            delay = base_delay * (2 ** (attempt - 1))
            log.info("Retrying in %.1fs...", delay)
            sleeper(delay)

    assert last_error is not None
    raise last_error


def inject_version(charm_paths: Iterable[Path], version: str) -> None:
    """Add a version file to each .charm archive if one is not already present."""
    for charm_path in charm_paths:
        with zipfile.ZipFile(charm_path, "a") as archive:
            if "version" not in archive.namelist():
                archive.writestr("version", f"{version}\n")
                log.info("Injected version=%s into %s", version, charm_path.name)


def parse_upload_revision(stdout: str) -> int:
    """Extract the uploaded revision integer from `charmcraft upload --format json` output."""
    text = stdout.strip()
    candidates = [text, *reversed(text.splitlines())]
    for candidate in candidates:
        candidate = candidate.strip()
        if not candidate:
            continue
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and "revision" in payload:
            return int(payload["revision"])
    raise ValueError(f"Could not parse revision from charmcraft upload output: {stdout!r}")


def parse_resource_revision(stdout: str, charm: str, resource: str) -> int:
    """Extract the topmost revision from `charmcraft resource-revisions` table output."""
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if len(lines) < 2:
        raise ValueError(f"Resource '{resource}' for '{charm}' has no uploaded revisions.")
    first_token = lines[1].split()[0]
    try:
        return int(first_token)
    except ValueError as err:
        raise ValueError(
            f"Unexpected resource-revisions output for {charm}/{resource}: {stdout!r}"
        ) from err


def upload_charms(
    charm_name: str,
    tag_prefix: str,
    charm_paths: Sequence[Path],
    manifest_path: Path,
    *,
    attempts: int = DEFAULT_ATTEMPTS,
    base_delay: float = DEFAULT_BASE_DELAY,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleeper: Callable[[float], None] = time.sleep,
) -> list[UploadedCharm]:
    """Upload all charm files without releasing and persist the revision manifest."""
    if not charm_paths:
        raise ValueError(f"No charm files provided for {charm_name}")

    uploaded: list[UploadedCharm] = []
    for charm_path in charm_paths:
        log.info("Uploading %s (no release)...", charm_path.name)
        proc = run_with_retry(
            ["charmcraft", "upload", "--format", "json", str(charm_path)],
            attempts=attempts,
            base_delay=base_delay,
            runner=runner,
            sleeper=sleeper,
        )
        revision = parse_upload_revision(proc.stdout)
        log.info("Uploaded %s as %s rev %d", charm_path.name, charm_name, revision)
        uploaded.append(
            UploadedCharm(
                charm=charm_name,
                tag_prefix=tag_prefix,
                revision=revision,
                file=charm_path.name,
            )
        )

    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps([asdict(item) for item in uploaded], indent=2) + "\n",
        encoding="utf-8",
    )
    return uploaded


def latest_resource_revision(
    charm: str,
    resource: str,
    *,
    attempts: int = DEFAULT_ATTEMPTS,
    base_delay: float = DEFAULT_BASE_DELAY,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleeper: Callable[[float], None] = time.sleep,
) -> int:
    """Resolve the newest uploaded revision of a Charmhub resource."""
    proc = run_with_retry(
        ["charmcraft", "resource-revisions", charm, resource],
        attempts=attempts,
        base_delay=base_delay,
        runner=runner,
        sleeper=sleeper,
    )
    return parse_resource_revision(proc.stdout, charm, resource)


def load_manifests(manifests_dir: Path, required_charms: Sequence[str]) -> list[UploadedCharm]:
    """Load and validate uploaded charm manifests produced by the upload phase."""
    entries: list[UploadedCharm] = []
    for manifest_file in sorted(manifests_dir.glob("*.json")):
        raw = json.loads(manifest_file.read_text(encoding="utf-8"))
        for item in raw:
            entries.append(
                UploadedCharm(
                    charm=str(item["charm"]),
                    tag_prefix=str(item["tag_prefix"]),
                    revision=int(item["revision"]),
                    file=str(item["file"]),
                )
            )

    if not entries:
        raise ValueError(f"No uploaded charm manifests found in {manifests_dir}")

    present_charms = {entry.charm for entry in entries}
    missing = sorted(set(required_charms) - present_charms)
    if missing:
        raise ValueError(f"Refusing split release: missing manifests for {', '.join(missing)}")

    # Deduplicate identical (charm, revision) pairs in deterministic order.
    deduped: dict[tuple[str, int], UploadedCharm] = {}
    for entry in sorted(entries, key=lambda e: (e.charm, e.revision)):
        deduped[(entry.charm, entry.revision)] = entry
    return list(deduped.values())


def ensure_github_release(
    entry: UploadedCharm,
    channel: str,
    commit: str,
    resources: dict[str, int],
    *,
    attempts: int = DEFAULT_ATTEMPTS,
    base_delay: float = DEFAULT_BASE_DELAY,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleeper: Callable[[float], None] = time.sleep,
) -> None:
    """Create a GitHub release for the published revision if the tag does not exist yet."""
    tag = f"{entry.tag_prefix}-rev{entry.revision}"
    probe = runner(["gh", "release", "view", tag], capture_output=True, text=True, check=False)
    if probe.returncode == 0:
        log.info("GitHub release %s already exists, skipping", tag)
        return

    timestamp = datetime.now(timezone.utc).strftime("%H:%M UTC on %d %b %Y")
    res_lines = [
        f"    -  {name}:\n       resource-revision: {rev}"
        for name, rev in sorted(resources.items())
    ]
    notes = (
        "resources:\n\n" + "\n".join(res_lines) + f"\n\nReleased to '{channel}' at {timestamp}\n"
    )
    run_with_retry(
        [
            "gh",
            "release",
            "create",
            tag,
            "--target",
            commit,
            "--title",
            f"Revision {entry.revision}",
            "--notes",
            notes,
            "--generate-notes",
        ],
        attempts=attempts,
        base_delay=base_delay,
        runner=runner,
        sleeper=sleeper,
    )


def release_charms(
    manifests_dir: Path,
    channel: str,
    commit: str,
    resources: Sequence[str],
    required_charms: Sequence[str],
    *,
    create_releases: bool = True,
    attempts: int = DEFAULT_ATTEMPTS,
    base_delay: float = DEFAULT_BASE_DELAY,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleeper: Callable[[float], None] = time.sleep,
) -> list[UploadedCharm]:
    """Release all uploaded revisions to Charmhub after the upload barrier passes."""
    entries = load_manifests(manifests_dir, required_charms)

    resource_revs: dict[str, dict[str, int]] = {}
    for charm in sorted({entry.charm for entry in entries}):
        resource_revs[charm] = {
            res: latest_resource_revision(
                charm,
                res,
                attempts=attempts,
                base_delay=base_delay,
                runner=runner,
                sleeper=sleeper,
            )
            for res in resources
        }

    for entry in entries:
        cmd = [
            "charmcraft",
            "release",
            entry.charm,
            "--revision",
            str(entry.revision),
            "--channel",
            channel,
        ]
        for res_name, res_rev in sorted(resource_revs[entry.charm].items()):
            cmd.extend(["--resource", f"{res_name}:{res_rev}"])
        log.info("Releasing %s rev %d to %s", entry.charm, entry.revision, channel)
        run_with_retry(
            cmd,
            attempts=attempts,
            base_delay=base_delay,
            runner=runner,
            sleeper=sleeper,
        )

    if create_releases:
        for entry in entries:
            ensure_github_release(
                entry,
                channel,
                commit,
                resource_revs[entry.charm],
                attempts=attempts,
                base_delay=base_delay,
                runner=runner,
                sleeper=sleeper,
            )

    return entries


def _parse_charms_csv(raw: str) -> list[Path]:
    return [Path(part.strip()) for part in raw.split(",") if part.strip()]


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_ver = subparsers.add_parser("inject-version", help="Add version file to .charm archives")
    p_ver.add_argument("--version", required=True, help="Short commit SHA to write into version")
    p_ver.add_argument("--charms", required=True, help="Comma-separated .charm file paths")

    p_up = subparsers.add_parser("upload", help="Upload .charm files without releasing")
    p_up.add_argument("--charm", required=True, help="Charm name on Charmhub")
    p_up.add_argument("--tag-prefix", required=True, help="GitHub release tag prefix")
    p_up.add_argument("--charms", required=True, help="Comma-separated .charm file paths")
    p_up.add_argument("--manifest", required=True, type=Path, help="Output manifest JSON path")
    p_up.add_argument("--attempts", type=int, default=DEFAULT_ATTEMPTS)
    p_up.add_argument("--base-delay", type=float, default=DEFAULT_BASE_DELAY)

    p_rel = subparsers.add_parser("release", help="Release all uploaded revisions to a channel")
    p_rel.add_argument("--channel", required=True, help="Destination Charmhub channel")
    p_rel.add_argument("--manifests-dir", required=True, type=Path)
    p_rel.add_argument("--commit", required=True, help="Target commit SHA for GitHub releases")
    p_rel.add_argument(
        "--resource",
        action="append",
        default=[],
        help="Charmhub resource name to attach (repeatable)",
    )
    p_rel.add_argument(
        "--require-charm",
        action="append",
        default=[],
        help="Charm name that must be present in manifests (repeatable)",
    )
    p_rel.add_argument("--skip-github-releases", action="store_true")
    p_rel.add_argument("--attempts", type=int, default=DEFAULT_ATTEMPTS)
    p_rel.add_argument("--base-delay", type=float, default=DEFAULT_BASE_DELAY)

    args = parser.parse_args(argv)
    if args.command == "inject-version":
        inject_version(_parse_charms_csv(args.charms), args.version)
    elif args.command == "upload":
        upload_charms(
            args.charm,
            args.tag_prefix,
            _parse_charms_csv(args.charms),
            args.manifest,
            attempts=args.attempts,
            base_delay=args.base_delay,
        )
    elif args.command == "release":
        release_charms(
            args.manifests_dir,
            args.channel,
            args.commit,
            args.resource,
            args.require_charm,
            create_releases=not args.skip_github_releases,
            attempts=args.attempts,
            base_delay=args.base_delay,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
