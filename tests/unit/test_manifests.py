# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import json
import re
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest
from ops.model import ActiveStatus, BlockedStatus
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
            r"ghcr.io/canonical/cdk/(?:"
            r"k8snetworkplumbingwg/multus-cni:v\d+\.\d+\.\d+|"
            r"ubuntu/python:[^@]+@sha256:[0-9a-f]{64})",
            container.image,
        )
    # v4+ Multus images are distroless; 3.x lacks thin_entrypoint.
    major = int(spec.containers[0].image.rsplit(":", 1)[1].split(".")[0][1:])
    assert (major >= 4) == (command == ["/thin_entrypoint"])
    selected = manifests.current_release
    assert (len(spec.containers) == 2) == (selected in {"v4.2.4", "v4.3.2"})
    expected_watchers = 1 if selected == "v4.3.2" else 0
    assert spec.containers[0].args.count("--force-config-watch") == expected_watchers
    repeated = next(
        resource.resource
        for resource in manifests.resources
        if resource.kind == "DaemonSet"
    )
    repeated_args = repeated.spec.template.spec.containers[0].args
    assert repeated_args.count("--force-config-watch") == expected_watchers


@pytest.mark.parametrize("deployed", [True, False])
@pytest.mark.parametrize(
    "handler",
    ["_install_or_upgrade", "_on_config_changed", "_update_status"],
)
def test_unknown_legacy_image_blocks_reconciliation(harness, deployed, handler):
    """Never infer a version from the historical mutable selector or replace it."""
    harness.update_config({"release": "v4.0"})
    charm = harness.charm
    charm.stored.deployed = deployed
    with mock.patch.object(
        charm.manifests, "apply_manifests"
    ) as apply, mock.patch.object(charm.nad_manager, "apply_manifests") as apply_nads:
        getattr(charm, handler)(mock.MagicMock())
    apply.assert_not_called()
    apply_nads.assert_not_called()
    assert isinstance(charm.unit.status, BlockedStatus)
    assert "Inspect running image digests" in charm.unit.status.message
    assert "explicit patch" in charm.unit.status.message


@pytest.mark.parametrize(
    "handler,collector_method",
    [
        ("_sync_resources", "apply_missing_resources"),
        ("_scrub_resources", "scrub_resources"),
    ],
)
def test_legacy_actions_cannot_bypass_guard(harness, handler, collector_method):
    harness.update_config({"release": "v4.0"})
    event = mock.MagicMock()
    with mock.patch.object(harness.charm.collector, collector_method) as collect:
        getattr(harness.charm, handler)(event)
    collect.assert_not_called()
    event.fail.assert_called_once_with(harness.charm.unit.status.message)


def test_explicit_patch_choice_unblocks_upgrade(harness):
    harness.update_config({"release": "v4.0"})
    charm = harness.charm
    charm.stored.deployed = True
    charm._install_or_upgrade(mock.MagicMock())
    assert isinstance(charm.unit.status, BlockedStatus)
    with mock.patch.object(charm.manifests, "apply_manifests") as apply, mock.patch(
        "charm.Collector.unready", new_callable=mock.PropertyMock, return_value=[]
    ):
        harness.update_config({"release": "v4.3.2"})
        charm._install_or_upgrade(mock.MagicMock())
        apply.assert_called_once()
    assert isinstance(charm.unit.status, ActiveStatus)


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
    """Refresh re-applies the selected release; newer releases are explicit opt-ins."""
    expected = user_release or "v3.9.1"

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


@pytest.mark.parametrize("release", ["v4.2.4", "v4.3.2"])
def test_rendered_migration_moves_only_verified_stale_config(
    harness, tmp_path, release
):
    """The projected helper actually migrates node files without touching the primary."""
    harness.update_config({"release": release})
    resources = {
        resource.kind: resource.resource
        for resource in harness.charm.manifests.resources
    }
    script = tmp_path / "migration.py"
    script.write_text(resources["ConfigMap"].data["cni-migration.py"])
    directory = tmp_path / "cni"
    directory.mkdir()
    primary = {
        "cniVersion": "1.0.0",
        "name": "primary",
        "plugins": [{"type": "calico"}],
    }
    old = {
        "name": "multus-cni-network",
        "cniVersion": "0.3.1",
        "type": "multus",
        "delegates": [{"type": "calico"}],
    }
    replacement = {
        "cniVersion": "1.0.0",
        "name": "multus-cni-network",
        "plugins": [{"type": "multus", "delegates": [primary]}],
    }
    primary_path = directory / "10-calico.conflist"
    old_path = directory / "00-multus.conf"
    replacement_path = directory / "00-multus.conflist"
    primary_path.write_text(json.dumps(primary))
    old_path.write_text(json.dumps(old))
    replacement_path.write_text(json.dumps(replacement))
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    command = [sys.executable, str(script), "--directory", str(directory)]
    assert subprocess.run(command + ["--check"], check=False).returncode == 1
    with subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as process:
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if not old_path.exists() or process.poll() is not None:
                    break
                time.sleep(0.02)
            assert (
                not old_path.exists()
            ), "Rendered migration helper did not migrate stale config"
        finally:
            process.terminate()
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=5)
    backups = list((directory / ".multus-backups").rglob("00-multus.conf"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == before["00-multus.conf"]
    assert primary_path.read_bytes() == before["10-calico.conflist"]
    assert replacement_path.read_bytes() == before["00-multus.conflist"]
    assert subprocess.run(command + ["--check"], check=False).returncode == 0
