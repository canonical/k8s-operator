# Creating a stable release

This document outlines the process for publishing a Canonical Kubernetes stable release.

## Background

### Repository branching

This repositories used by Canonical Kubernetes has a branch scheme to provide a
consistent release experience. Any external or shared repositories are forked
into the `charmed-kubernetes` github organization and have the following branches:

* `main`: The primary development branch. Merges are made against this branch as they are approved.
* `release-1.xx`: The release branch. New major releases are branched from `main`.
* `release-1.xx`. Bug fix releases have specific commits committed to `release-1.xx` from a `bugfix_1.xx_<bugid>` branch via a pull-request.

Tags are used to mark releases on the `release-1.xx` branch.

### Feature freeze

In the weeks prior to a stable release the team goes into a feature freeze. At this
time only bugfixes and concentration on resolving any other outstanding issues
will take place for the first week of this freeze.

The remaining tasks will still be completed at the time of feature freeze giving
Solutions QA a solid base to test from.

### Conflict resolution

At the time of the feature freeze, new `release-1.xx` branches are created to match
the default repo branch per the documentation below. During the feature freeze and
Solutions QA period, fixes which need to be applied to address CI or QA failures
(and only those specific fixes) are merged to the respective release branches.

## Prepare continuous integration

### Prepare next stable release

It's required to open tracks and building relevant snaps and 
charms that will be used in the new `edge` channel.

Create the track by following the documentation below:
* <https://discourse.charmhub.io/t/self-service-creation-of-tracks-now-available-to-charm-developers/10910>

An example request would be:

```bash
curl https://api.charmhub.io/v1/charm/k8s/tracks -X POST -H'Content-type: application/json' -H "$CHARMHUB_MACAROON_HEADER" -d '[{"name": "1.36"}]'
```

Ensure the track is created by querying the charm:

```bash
curl https://api.charmhub.io/v1/charm/k8s -H'Content-type: application/json' -H "$CHARMHUB_MACAROON_HEADER" | jq
```

**NOTE**: Make sure tracks are created for both `k8s` and `k8s-worker` charms.

## Preparing the release

### Create release branches for this repo

* **URL**: <https://github.com/canonical/k8s-operator/branches>
* **New Branch**: release-1.XX
* **source**:  main

We need to create a `release-1.xx` branch from `main`.
This will be our snapshot from which we test, fix, and subsequently
promote to the new release.

![Create Branch Dialog](create-branch-dialog.png)

### Pin snap channel in the release branches

Set the snap channel or per-architecture revision in [snap_installation.yaml]
on `release-1.xx`. Promoting a snap in the Snap Store does not update revision
pins in published charms.

- Example with `channel`:

```yaml
amd64:
- install-type: store
  name: k8s
  channel: 1.32-classic/stable
  classic: true
```

- Example with `revision`:

```yaml
amd64:
- install-type: store
  name: k8s
  revision: 2500
```

[auto-update-snap-revision] proposes revision pin updates on a schedule.

### Update the `literals.py` file

Look at the changes made to `charms/worker/k8s/src/literals.py` in the example commit below.
Make sure to adjust the changes according to the release you're making. This commit was
in preparation of the `1.35` release.

* <https://github.com/canonical/k8s-operator/pull/830/changes>

### Build charms from the release branches

[publish-charms] publishes both charms to `1.xx/beta` after a merge to
`release-1.xx`. Merges to `main` publish to `latest/edge`.

## Internal verification

### Make sure all tests are passing

Verify that release-branch PR CI and the [nightly tests] pass. A green job can
still skip cloud-specific tests.

- If CI skipped the [OpenStack tests], run them with an active Juju controller on
  OpenStack:
  ```shell
  tox run -e integration -- -k test_openstack.py --apply-proxy --model test-openstack --no-juju-teardown
  ```

### Promote charms to candidate

After [publish-charms] succeeds, verify that both `1.xx/beta` charms reference
the intended snap for each architecture. Run [Promote charms] on `release-1.xx`
with `charm=all`, `origin-risk=beta`, and `destination-risk=candidate`.

### Notify quality team

Verify both intended charm revisions are live in `1.xx/candidate`. The
[release SQA workflow] can promote revisions with passing plans immediately.

Dispatch it on `main` with this `tox_args` value:

```text
--supported-tracks=1.xx --from-risk=candidate --to-risk=stable
```

If the workflow is disabled, enable it for the dispatch and disable it again to
keep the nightly schedule off.

Check **Process charms** for the SQA test plan IDs and the charm revisions they
cover. Share the plans with Solutions QA. A successful workflow run is not an
SQA pass.

## Performing the release

### Document release notes

* Bug fixes
* Enhancements
* Known Limitations/Issues

### Promote charms to stable

Once the snap is in stable and SQA has passed for the exact candidate charm
revisions, dispatch the [release SQA workflow] again with the same inputs.
Verify both charms in `1.xx/stable` on Charmhub.

### Send announcement

Email announcement to k8s-crew with any relevant information.

# Fin

<!-- LINKS -->
[snap_installation.yaml]: ../../../charms/worker/k8s/templates/snap_installation.yaml
[auto-update-snap-revision]: ../../../.github/workflows/auto-update-snap-revision.yaml
[publish-charms]: ../../../.github/workflows/publish-charms.yaml
[OpenStack tests]: ../../../tests/integration/test_openstack.py
[nightly tests]: ../../../.github/workflows/nightly.yaml
[Promote charms]: https://github.com/canonical/k8s-operator/actions/workflows/promote-charms.yaml
[release SQA workflow]: https://github.com/canonical/canonical-kubernetes-release-ci/actions/workflows/k8s-operator-charm-release.yaml
