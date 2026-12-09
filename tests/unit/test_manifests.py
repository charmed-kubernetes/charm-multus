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
