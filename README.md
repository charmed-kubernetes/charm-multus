# Multus charm

This is a charm for running Multus CNI on Charmed Kubernetes.

This charm is maintained along with the components of Charmed Kubernetes. For
full information, please visit the
[official Charmed Kubernetes docs](https://ubuntu.com/kubernetes/docs/cni-multus).

## Bundled releases

The `release` option defaults to Multus v3.9.1. Bundled opt-in patch releases
include v3.9.3, v4.0.2, v4.1.4, v4.2.4 and v4.3.2; select one explicitly
(for example, `juju config multus release=v4.3.2`). The charm retains the **thin plugin**
deployment: Multus discovers the existing primary CNI configuration and adds
secondary interfaces from `NetworkAttachmentDefinition` resources. It does not
switch an existing installation to the thick daemon/shim architecture.

Upstream [supports Kubernetes versions maintained by the Kubernetes community](https://github.com/k8snetworkplumbingwg/multus-cni/blob/v4.3.2/docs/development.md#which-kubernetes-version-is-supported-in-multus),
which [includes Kubernetes 1.36](https://kubernetes.io/releases/). Bundling older
Multus releases does not imply they have been validated with Kubernetes 1.36.

The historical `release=v4.0` bundle predates the upstream v4.0.0 release: it is
the 3.9-generation thin manifest (`/entrypoint.sh` plus a `cp` init container),
which v4.0.0 and later distroless images cannot run. Its images previously
followed the mutable `stable` tag, which in the Charmed Kubernetes registries
(`ghcr.io/canonical/cdk`, `rocks.canonical.com:443/cdk`) resolves to the same
digest as v3.9.1; both images are now pinned to v3.9.1. Because a custom
`image-registry` may have resolved `stable` to a different image, the charm
**blocks reconciliation while `release=v4.0` is selected**, including resource
sync/scrub actions, rather than replacing whatever is running. Inspect the
running container/init-container image digests, then explicitly configure a
patch release (for example, `juju config multus release=v4.3.2`) appropriate for
the installed version and cluster. Existing workloads and NADs are left untouched
until that choice. New installations should also choose a patch release. The
v3.9.1 bundle is unchanged.

To import a selected release, preserving its upstream thin-plugin manifest and
pinning both container images to the release tag:

```bash
python3 upstream/update.py v3.9.3 v4.0.2 v4.1.4 v4.2.4 v4.3.2
python3 upstream/update.py --check v3.9.3 v4.0.2 v4.1.4 v4.2.4 v4.3.2
```

Keep `upstream/multus/version` and the `release` default in `charmcraft.yaml` at
v3.9.1; new manifests are opt-in additions, not a default upgrade. Before rolling
out a charm upgrade, ensure its images exist in the
configured `image-registry` and validate primary-network connectivity, existing
attachments, and creation/deletion of secondary-network pods during the rolling
DaemonSet update. Never remove the primary CNI configuration or the existing
NetworkAttachmentDefinitions as part of the upgrade.

### Automatic forward migration to `00-multus.conflist`

The 3.x entrypoint writes `/etc/cni/net.d/00-multus.conf`. With an explicitly
selected v4.2.4 or v4.3.2 and a primary CNI configuration at version 1.0.0 or
later, the newer entrypoint writes `00-multus.conflist` instead. The charm patches
the Multus DaemonSet with a per-node migration helper so the old `.conf` cannot
continue shadowing a verified replacement `.conflist`.

The helper moves only the old `00-multus.conf` to a unique backup under
`/etc/cni/net.d/.multus-backups/`. It does so only after checking that the old
file is a Multus configuration and the replacement's Multus delegate exactly
matches the current primary CNI configuration. The primary CNI must use a valid
version of at least 1.0.0. A primary CNI file may be a single relative-basename
symlink to a regular file in the same directory, as with CK's Kube-OVN alias;
both link and target identities are checked without modifying either. Absolute,
parent/subdirectory, chained or dangling links, and symlinked Multus configs are
rejected. Malformed, foreign or stale configurations and changes observed during
validation are not accepted.

For safety, every active `.conf` and `.conflist` is validated, including trailing
files. An unrelated malformed file can therefore block readiness rather than
authorizing an uncertain migration. A file sorted ahead of Multus also blocks it.

For v4.3.2, the charm also enables the upstream
configuration watcher so later primary-CNI changes regenerate the replacement.
For v4.2.4, restart the Multus pods after a primary-CNI change; the helper waits
for the entrypoint to regenerate a matching replacement before moving anything.

No node-file edits are needed on the charm unit. The primary configuration,
replacement conflist, workloads and NetworkAttachmentDefinitions are not changed
by this migration. If the primary CNI moves below 1.0.0, the helper keeps the
`.conf`; the presence of both files alone never authorizes deletion. Older
selectors, including the default v3.9.1, retain their existing behavior.

The helper revalidates file snapshots before and after the atomic backup move.
If it observes a concurrent change, it attempts restoration without overwriting
a producer's newer file. Primary CNI writers do not share a lock with the helper,
so validation and rename are not a single transaction; retained backups and
fail-closed readiness do not replace live upgrade and connectivity testing.
The helper never prunes retained backups. Race restoration uses an exclusive
hard link so it cannot overwrite a newer source; a later in-place write to that
restored source also changes its linked backup. Preserve an independent copy
before maintenance that edits restored files in place.

The migration helper uses an immutable, multi-architecture Python 3.12 image.
Like the Multus images, it is rewritten through `image-registry`; mirror it
before selecting v4.2.4 or v4.3.2 in a registry-restricted deployment. Preserve
the multi-architecture index digest when mirroring, not just one platform's
manifest. With `image-registry` unset, the upstream image references are used.

After an explicit version change, verify the DaemonSet is ready on every node
and create a test pod to check primary networking, DNS, its requested secondary
interface and the `k8s.v1.cni.cncf.io/network-status` annotation. Pending or unsafe
forward migration keeps the helper unready rather than silently reporting success.
The helper logs refusal reasons when they change, and failed readiness probes
include the reason in their output. SIGTERM finishes an in-progress filesystem
operation and exits without waiting through the idle polling interval.

