# Multus charm

This is a charm for running Multus CNI on Charmed Kubernetes.

This charm is maintained along with the components of Charmed Kubernetes. For
full information, please visit the
[official Charmed Kubernetes docs](https://ubuntu.com/kubernetes/docs/cni-multus).

## Bundled releases

The `release` option defaults to Multus v4.3.2. The 3.x releases write a
`cniVersion` 0.3.1 Multus configuration, which cannot return the `cniVersion`
1.0.0 results of Calico 3.32 (Charmed Kubernetes 1.36). Bundled releases
v3.9.1, v3.9.3, v4.0.2, v4.1.4 and v4.2.4 remain selectable (for example,
`juju config multus release=v4.2.4`). The charm retains the **thin plugin**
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
digest as v3.9.1; both images are now pinned to v3.9.1. If a custom
`image-registry` resolved `stable` to a different image, select an explicit
patch release instead. The v3.9.1 bundle is unchanged.

To import a selected release, preserving its upstream thin-plugin manifest and
pinning both container images to the release tag:

```bash
python3 upstream/update.py v3.9.3 v4.0.2 v4.1.4 v4.2.4 v4.3.2
python3 upstream/update.py --check v3.9.3 v4.0.2 v4.1.4 v4.2.4 v4.3.2
```

Keep `upstream/multus/version` and the `release` default in `charmcraft.yaml`
in sync (v4.3.2). Before rolling out a charm upgrade, ensure its images exist in the
configured `image-registry` and validate primary-network connectivity, existing
attachments, and creation/deletion of secondary-network pods during the rolling
DaemonSet update. Never remove the primary CNI configuration or the existing
NetworkAttachmentDefinitions as part of the upgrade.

### Stale `00-multus.conf` after upgrading to v4.2.4 or later

The 3.x entrypoint writes `/etc/cni/net.d/00-multus.conf`. Switching an existing
v3.9.x deployment to v4.2.4 or later on a primary CNI with `cniVersion` 1.0.0 or
later makes the thin plugin write `00-multus.conflist` instead, leaving the old
`00-multus.conf` in place. After the rollout completes, remove
`/etc/cni/net.d/00-multus.conf` on each node.
