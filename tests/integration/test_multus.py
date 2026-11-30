import asyncio
import json
import logging
import re
import time
from pathlib import Path

import pytest
from lightkube.resources.core_v1 import Pod

from cni_test_support import contents, primary_config

log = logging.getLogger(__name__)


@pytest.mark.abort_on_fail
async def test_deploy_charm(ops_test, k8s_model, kubectl):
    charm = next(Path(".").glob("multus*.charm"), None)
    if not charm:
        log.info("Building Charm...")
        charm = await ops_test.build_charm(".")

    _, k8s_alias = k8s_model
    with ops_test.model_context(k8s_alias) as model:
        await model.deploy(
            entity_url=charm.resolve(),
            trust=True,
            config={"image-registry": ""},
        )

        await model.block_until(lambda: "multus" in model.applications, timeout=60 * 3)
        await model.wait_for_idle(status="active", timeout=60 * 5)
        config = await model.applications["multus"].get_config()
        assert config["release"]["value"] == "v3.9.1"

    await kubectl(
        "rollout",
        "status",
        "daemonset/kube-multus-ds",
        "-n",
        "kube-system",
        "--timeout=300s",
    )
    daemonset = json.loads(
        await kubectl(
            "get", "daemonset/kube-multus-ds", "-n", "kube-system", "-o", "json"
        )
    )
    container = next(
        item
        for item in daemonset["spec"]["template"]["spec"]["containers"]
        if item["name"] == "kube-multus"
    )
    assert container["image"].endswith(":v3.9.1"), container["image"]

    # wait until all kubernetes-worker units have multus CNI config installed
    deadline = time.time() + 600
    for unit in ops_test.model.applications["kubernetes-worker"].units:
        log.info("waiting for Multus config on unit %s" % unit.name)
        while time.time() < deadline:
            rc, _, _ = await ops_test.juju(
                "ssh",
                "-m",
                ops_test.model_full_name,
                unit.name,
                "--",
                "sudo",
                "ls",
                "/etc/cni/net.d",
                "|",
                "grep",
                "multus",
            )
            if rc == 0:
                break
            await asyncio.sleep(1)
        else:
            pytest.fail("timed out waiting for Multus config on unit %s" % unit.name)


async def test_pod_interfaces(multinic_pod, kubectl_exec):
    pod = "multinicpod"
    output = await kubectl_exec(pod, "default", "ip a")
    matches = re.findall(r"inet\s10.166.0.\d+\/16", output)
    assert len(matches) == 2


def replacement_matches(snapshot):
    if "00-multus.conflist" not in snapshot:
        return False
    try:
        _, primary = primary_config(snapshot)
        replacement = json.loads(contents(snapshot["00-multus.conflist"]))
        plugin = replacement["plugins"][0]
        return all(
            (
                replacement["cniVersion"] == "1.0.0",
                plugin["type"] == "multus",
                plugin["delegates"] == [primary],
            )
        )
    except (ValueError, KeyError, IndexError, TypeError):
        return False


def migration_backups(snapshot):
    return {
        name: entry
        for name, entry in snapshot.items()
        if name.startswith(".multus-backups/") and name.endswith("/00-multus.conf")
    }


def assert_primary_preserved(cni, node, snapshot):
    for name, entry in cni.expected[node].items():
        if name in ("00-multus.conf", "00-multus.conflist"):
            continue
        assert (
            snapshot.get(name) == entry
        ), f"CNI file changed unexpectedly: {node}:{name}"
    expected_active = {
        name
        for name in cni.expected[node]
        if "/" not in name and name != "00-multus.conf"
    } | {"00-multus.conflist"}
    assert {name for name in snapshot if "/" not in name} == expected_active


async def assert_network_usable(
    k8s_client, kubectl, cni, network, stage, transition=None
):
    """Create fresh pods on every Multus node and test both interfaces and DNS."""
    client, _ = k8s_client
    names = []
    namespace, nad = network.split("/")
    provider = f"{nad}.{namespace}.ovn"
    try:
        for index, node in enumerate(cni.observers):
            for role in range(2):
                name = f"migration-{stage}-{index}-{role}"
                names.append(name)
                client.create(
                    Pod.from_dict(
                        {
                            "apiVersion": "v1",
                            "kind": "Pod",
                            "metadata": {
                                "name": name,
                                "namespace": "default",
                                "annotations": {"k8s.v1.cni.cncf.io/networks": network},
                            },
                            "spec": {
                                "nodeName": node,
                                "tolerations": [{"operator": "Exists"}],
                                "containers": [
                                    {
                                        "name": "samplepod",
                                        "image": (
                                            "docker.io/library/alpine:3.22@sha256:"
                                            "49340b346798875b5592e5d420241f2f"
                                            "9cfba5f47e62ebb1446a1b34734e898f"
                                        ),
                                        "command": ["/bin/sh", "-c", "sleep 86400"],
                                    }
                                ],
                            },
                        }
                    )
                )
        await kubectl(
            "wait",
            "-n",
            "default",
            *(f"pod/{name}" for name in names),
            "--for=condition=Ready",
            "--timeout=300s",
        )
        pods = json.loads(
            await kubectl("get", "pods", "-n", "default", *names, "-o", "json")
        )["items"]
        ip_names = [f"{name}.default.{provider}" for name in names]
        allocations = json.loads(
            await kubectl("get", "ips.kubeovn.io", *ip_names, "-o", "json")
        )["items"]
        assert {item["metadata"]["name"] for item in allocations} == set(ip_names)
        if transition is not None:
            await transition()
        addresses = {}
        for pod in pods:
            name = pod["metadata"]["name"]
            status = json.loads(
                pod["metadata"]["annotations"]["k8s.v1.cni.cncf.io/network-status"]
            )
            primary = next(item for item in status if item.get("default"))
            secondary = next(item for item in status if item["name"] == network)
            primary_ip = pod["status"]["podIP"]
            assert primary_ip in primary["ips"], status
            assert primary["interface"] == "eth0", status
            assert secondary["interface"] == "net1", status
            secondary_ip = next(
                ip for ip in secondary["ips"] if ip.startswith("10.167.")
            )
            assert primary_ip != secondary_ip
            addresses[name] = (pod["spec"]["nodeName"], primary_ip, secondary_ip)
            for interface, address in (("eth0", primary_ip), ("net1", secondary_ip)):
                output = await kubectl(
                    "exec",
                    "-n",
                    "default",
                    name,
                    "--",
                    "ip",
                    "-4",
                    "addr",
                    "show",
                    "dev",
                    interface,
                )
                assert f"inet {address}/" in output, output
            await kubectl(
                "exec",
                "-n",
                "default",
                name,
                "--",
                "nslookup",
                "kubernetes.default.svc.cluster.local",
            )
        for name, (node, _, _) in addresses.items():
            peers = [
                peer
                for peer, address in addresses.items()
                if peer != name and address[0] == node
            ]
            remote = next(
                (peer for peer, address in addresses.items() if address[0] != node),
                None,
            )
            if remote:
                peers.append(remote)
            for peer in peers:
                _, primary_ip, secondary_ip = addresses[peer]
                for interface, address in (
                    ("eth0", primary_ip),
                    ("net1", secondary_ip),
                ):
                    await kubectl(
                        "exec",
                        "-n",
                        "default",
                        name,
                        "--",
                        "ping",
                        "-I",
                        interface,
                        "-c",
                        "2",
                        "-W",
                        "3",
                        address,
                    )
    finally:
        if names:
            await kubectl(
                "delete",
                "pods",
                "-n",
                "default",
                *names,
                "--ignore-not-found",
                "--timeout=180s",
            )
            await kubectl(
                "wait",
                *(f"ips.kubeovn.io/{name}.default.{provider}" for name in names),
                "--for=delete",
                "--timeout=180s",
            )


@pytest.mark.parametrize("release", ["v4.2.4", "v4.3.2"])
async def test_automatic_forward_cni_migration(
    ops_test, k8s_model, k8s_client, kubectl, node_cni, migration_network, release
):
    """Exercise the injected sidecar, including a later primary-CNI change."""
    cni = node_cni
    first_backups = {}
    _, alias = k8s_model

    async def forward_transition():
        await cni.set_primary_version("1.0.0")
        with ops_test.model_context(alias) as model:
            await model.applications["multus"].set_config({"release": release})
            await model.wait_for_idle(status="active", timeout=60 * 5)
        await kubectl(
            "rollout",
            "status",
            "daemonset/kube-multus-ds",
            "-n",
            "kube-system",
            "--timeout=300s",
        )
        daemonset = json.loads(
            await kubectl(
                "get", "daemonset/kube-multus-ds", "-n", "kube-system", "-o", "json"
            )
        )
        container = next(
            item
            for item in daemonset["spec"]["template"]["spec"]["containers"]
            if item["name"] == "kube-multus"
        )
        assert container["image"].endswith(f":{release}"), container["image"]
        await cni.wait_for(
            lambda node, snapshot: (
                "00-multus.conf" not in snapshot and replacement_matches(snapshot)
            ),
            "automatic modern-CNI migration",
        )
        for node in cni.observers:
            snapshot = await cni.snapshot(node)
            assert_primary_preserved(cni, node, snapshot)
            backups = migration_backups(snapshot)
            newly_created = set(backups) - set(migration_backups(cni.originals[node]))
            assert len(newly_created) == 1, (node, newly_created)
            backup = newly_created.pop()
            assert backups[backup] == cni.originals[node]["00-multus.conf"]
            first_backups[node] = {backup: backups[backup]}

    await assert_network_usable(
        k8s_client, kubectl, cni, migration_network, "spanning", forward_transition
    )
    await assert_network_usable(k8s_client, kubectl, cni, migration_network, "modern")

    # v4.3.2 watches the primary; v4.2.4 regenerates config on pod restart.
    # The sidecar must preserve .conf while the primary requires a pre-1.0 format.
    await cni.set_primary_version("0.4.0")
    if release == "v4.2.4":
        await kubectl(
            "rollout", "restart", "daemonset/kube-multus-ds", "-n", "kube-system"
        )

    def legacy_matches(node, snapshot):
        if "00-multus.conf" not in snapshot:
            return False
        try:
            _, primary = primary_config(snapshot)
            legacy = json.loads(contents(snapshot["00-multus.conf"]))
            return all(
                (
                    legacy["cniVersion"] == "0.4.0",
                    legacy["type"] == "multus",
                    legacy["delegates"] == [primary],
                )
            )
        except (ValueError, KeyError, TypeError):
            return False

    await cni.wait_for(legacy_matches, "legacy primary config regeneration")
    await asyncio.sleep(6)
    legacy_configs = {}
    for node in cni.observers:
        snapshot = await cni.snapshot(node)
        assert legacy_matches(node, snapshot), node
        legacy_configs[node] = snapshot["00-multus.conf"]
        for name, entry in first_backups[node].items():
            assert snapshot[name] == entry
    await kubectl(
        "wait",
        "pods",
        "-n",
        "kube-system",
        "-l",
        "app=multus",
        "--for=condition=Ready",
        "--timeout=180s",
    )
    await assert_network_usable(k8s_client, kubectl, cni, migration_network, "legacy")

    # A second forward transition must not overwrite the retained first backup.
    await cni.set_primary_version("1.0.0")
    if release == "v4.2.4":
        await kubectl(
            "rollout", "restart", "daemonset/kube-multus-ds", "-n", "kube-system"
        )
    await cni.wait_for(
        lambda node, snapshot: (
            "00-multus.conf" not in snapshot and replacement_matches(snapshot)
        ),
        "forward migration after an installed primary-CNI change",
    )
    for node in cni.observers:
        snapshot = await cni.snapshot(node)
        assert_primary_preserved(cni, node, snapshot)
        backups = migration_backups(snapshot)
        for name, entry in first_backups[node].items():
            assert backups[name] == entry
        new_backups = set(backups)
        new_backups.difference_update(
            first_backups[node], migration_backups(cni.originals[node])
        )
        assert len(new_backups) == 1, (node, new_backups)
        assert backups[new_backups.pop()] == legacy_configs[node]
    await kubectl(
        "wait",
        "pods",
        "-n",
        "kube-system",
        "-l",
        "app=multus",
        "--for=condition=Ready",
        "--timeout=180s",
    )
    await assert_network_usable(k8s_client, kubectl, cni, migration_network, "remodern")
