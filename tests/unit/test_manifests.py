# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import re
from pathlib import Path

import pytest
from ops.testing import Harness

from charm import MultusCharm

BUNDLES = sorted(path.name for path in Path("upstream/multus/manifests").iterdir())


@pytest.fixture
def harness():
    harness = Harness(MultusCharm)
    harness.disable_hooks()
    harness.set_leader()
    harness.begin()
    yield harness
    harness.cleanup()


@pytest.mark.parametrize("release", [None, "", *BUNDLES])
def test_loadable_thin_bundles(harness, release):
    """All selectors and the default retain primary-CNI/NAD and image wiring."""
    if release is not None:
        harness.update_config({"release": release})
    manifests = harness.charm.manifests
    resources = {resource.kind: resource.resource for resource in manifests.resources}
    assert resources["CustomResourceDefinition"].metadata.name == (
        "network-attachment-definitions.k8s.cni.cncf.io"
    )
    daemonset = resources["DaemonSet"]
    assert daemonset.metadata.name == "kube-multus-ds"
    assert daemonset.metadata.namespace == "kube-system"
    assert daemonset.spec.selector.matchLabels == {"name": "multus"}
    assert daemonset.spec.updateStrategy.type == "RollingUpdate"
    spec = daemonset.spec.template.spec
    assert spec.hostNetwork
    assert spec.serviceAccountName == "multus"
    assert {volume.hostPath.path for volume in spec.volumes if volume.hostPath} == {
        "/etc/cni/net.d",
        "/opt/cni/bin",
    }
    assert "--multus-conf-file=auto" in spec.containers[0].args
    command = spec.containers[0].command
    assert command in [["/entrypoint.sh"], ["/thin_entrypoint"]]
    containers = spec.containers + spec.initContainers
    for container in containers:
        assert re.fullmatch(
            r"ghcr.io/canonical/cdk/k8snetworkplumbingwg/multus-cni:v\d+\.\d+\.\d+",
            container.image,
        )
    # v4+ Multus images are distroless; 3.x lacks thin_entrypoint.
    major = int(spec.containers[0].image.rsplit(":", 1)[1].split(".")[0][1:])
    assert (major >= 4) == (command == ["/thin_entrypoint"])


@pytest.mark.parametrize("release", [None, ""])
def test_default_release(harness, release):
    """Unset and empty release both deploy the v4.3.2 thin plugin."""
    if release is not None:
        harness.update_config({"release": release})
    assert harness.charm.manifests.current_release == "v4.3.2"
    daemonset = next(
        rsc.resource
        for rsc in harness.charm.manifests.resources
        if rsc.kind == "DaemonSet"
    )
    assert [
        container.image.rsplit(":", 1)[1]
        for container in daemonset.spec.template.spec.containers
    ] == ["v4.3.2"]


def _applied_daemonset_images(lk_client):
    return {
        container.image.rsplit(":", 1)[1]
        for call in lk_client.apply.call_args_list
        if call.args[0].kind == "DaemonSet"
        for container in call.args[0].spec.template.spec.containers
        if container.name == "kube-multus"
    }


@pytest.mark.parametrize("user_release", [None, "v3.9.1", "v4.3.2"])
def test_refresh_preserves_release_selection(lk_client, user_release):
    """Refresh re-applies the selected release, or the v4.3.2 default."""
    expected = user_release or "v4.3.2"

    installed = Harness(MultusCharm)
    installed.set_leader()
    if user_release:
        installed.update_config({"release": user_release})
    installed.begin_with_initial_hooks()
    assert _applied_daemonset_images(lk_client) == {expected}
    installed.cleanup()
    lk_client.apply.reset_mock()

    # `juju refresh`: upgrade-charm, then config-changed.
    refreshed = Harness(MultusCharm)
    refreshed.set_leader()
    if user_release:
        refreshed.update_config({"release": user_release})
    refreshed.begin()
    refreshed.charm.on.upgrade_charm.emit()
    refreshed.charm.on.config_changed.emit()
    assert _applied_daemonset_images(lk_client) == {expected}
    assert refreshed.charm.stored.deployed
    refreshed.cleanup()


@pytest.mark.parametrize(
    "registry", ["ghcr.io/canonical/cdk", "registry.test:5000/cdk"]
)
@pytest.mark.parametrize("release", BUNDLES)
def test_stale_conf_cleanup(harness, release, registry):
    """v4.0.2 and later remove only the 3.x 00-multus.conf before starting."""
    harness.update_config({"release": release, "image-registry": registry})
    daemonset = next(
        rsc.resource
        for rsc in harness.charm.manifests.resources
        if rsc.kind == "DaemonSet"
    )
    spec = daemonset.spec.template.spec
    cleanup = [c for c in spec.initContainers if c.name == "remove-stale-multus-conf"]
    others = [c for c in spec.containers + spec.initContainers if c not in cleanup]
    tag = spec.containers[0].image.rsplit(":", 1)[1]
    assert {c.image for c in others} == {
        f"{registry}/k8snetworkplumbingwg/multus-cni:{tag}"
    }
    if release in ("v3.9.1", "v3.9.3", "v4.0"):
        assert not cleanup
        return
    (container,) = cleanup
    assert spec.initContainers[-1] is container
    assert container.image == f"{registry}/k8snetworkplumbingwg/multus-cni:v3.9.1"
    assert container.command == ["rm", "-f", "/host/etc/cni/net.d/00-multus.conf"]
    assert [(m.name, m.mountPath) for m in container.volumeMounts] == [
        ("cni", "/host/etc/cni/net.d")
    ]
