import asyncio
import json
import logging
import re
import time
from pathlib import Path

import pytest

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
