import json
import logging
import random
import shlex
import string
from dataclasses import dataclass
from pathlib import Path
from typing import Tuple, Union

import pytest
import pytest_asyncio
import yaml
from kubernetes import config as k8s_config
from kubernetes.client import Configuration
from lightkube import Client, KubeConfig, codecs
from lightkube.generic_resource import load_in_cluster_generic_resources
from lightkube.models.meta_v1 import ObjectMeta
from lightkube.resources.core_v1 import Namespace, Pod
from pytest_operator.plugin import OpsTest

from cni_test_support import NodeCNI

log = logging.getLogger(__name__)


def pytest_addoption(parser):
    parser.addoption(
        "--k8s-cloud",
        action="store",
        help="Juju kubernetes cloud to reuse; if not provided, will generate a new cloud",
    )
    parser.addoption(
        "--default-base", default="", help="Override the bundle's machine default-base"
    )
    parser.addoption(
        "--series", default="", help="Legacy alias for a machine base override"
    )


@dataclass
class CharmedKubernetes:
    kubeconfig: Path
    model: str


@pytest_asyncio.fixture(scope="module")
async def charmed_kubernetes(ops_test):
    with ops_test.model_context("main") as model:
        deploy, control_plane_app = True, "kubernetes-control-plane"
        current_model = ops_test.request.config.option.model
        if current_model:
            control_plane_apps = [
                app_name
                for app_name, app in model.applications.items()
                if "kubernetes-control-plane" in app.charm_url
            ]
            if not control_plane_apps:
                pytest.fail(
                    f"Model {current_model} doesn't contain {control_plane_app} charm"
                )
            deploy, control_plane_app = False, control_plane_apps[0]

        if deploy:
            core = ops_test.Bundle("kubernetes-core", channel="edge")
            (core_path,) = await ops_test.async_render_bundles(core)
            core_yaml = yaml.safe_load(core_path.read_text())
            base = ops_test.request.config.getoption("--default-base")
            series = ops_test.request.config.getoption("--series")
            if base and series:
                raise ValueError("Only one of --default-base or --series may be set")
            series_to_base = {
                "focal": "ubuntu@20.04",
                "jammy": "ubuntu@22.04",
                "noble": "ubuntu@24.04",
            }
            overlays = [
                core_path,
                Path("tests/data/kube-ovn-overlay.yaml"),
                Path("tests/data/vsphere-overlay.yaml"),
            ]
            if base or series:
                if series:
                    base = series_to_base[series]
                else:
                    series = {v: k for k, v in series_to_base.items()}[base]
                if "default-base" in core_yaml:
                    override = {"default-base": base}
                elif "series" in core_yaml:
                    override = {"series": series}
                else:
                    raise KeyError(
                        "kubernetes-core has neither default-base nor series"
                    )
                override_path = ops_test.tmp_path / "machine-base-overlay.yaml"
                override_path.write_text(yaml.safe_dump(override))
                overlays.append(override_path)

            log.info("Rendering overlays...")
            bundle, *overlays = await ops_test.async_render_bundles(*overlays)

            log.info("Deploying k8s-core...")
            overlays = " ".join(f"--overlay={f}" for f in overlays)
            juju_cmd = (
                f"deploy -m {ops_test.model_full_name} {bundle} --trust {overlays}"
            )
            await ops_test.juju(*shlex.split(juju_cmd), fail_msg="Bundle deploy failed")

        await model.wait_for_idle(status="active", timeout=60 * 60)
        kubeconfig_path = ops_test.tmp_path / "kubeconfig"
        control_plane = model.applications[control_plane_app]
        (leader,) = [
            unit for unit in control_plane.units if await unit.is_leader_from_status()
        ]
        action = await leader.run_action("get-kubeconfig")
        action = await action.wait()
        assert action.status == "completed", action.results
        assert int(action.results["return-code"]) == 0, action.results
        assert "kubeconfig" in action.results, action.results
        kubeconfig_path.write_text(action.results["kubeconfig"])
        assert Path(kubeconfig_path).stat().st_size, "kubeconfig file is 0 bytes"
    yield CharmedKubernetes(kubeconfig_path, model)


@pytest.fixture(scope="module")
def module_name(request):
    return request.module.__name__.replace("_", "-")


@pytest_asyncio.fixture(scope="module")
async def k8s_client(charmed_kubernetes, module_name):
    rand_str = "".join(random.choices(string.ascii_lowercase + string.digits, k=5))
    namespace = f"{module_name}-{rand_str}"
    config = KubeConfig.from_file(charmed_kubernetes.kubeconfig)
    client = Client(
        config=config.get(),
        namespace=namespace,
        trust_env=False,
    )
    load_in_cluster_generic_resources(client)
    namespace_obj = Namespace(
        metadata=ObjectMeta(
            name=namespace,
            labels={"pod-security.kubernetes.io/enforce": "privileged"},
        )
    )
    log.info(f"Creating namespace {namespace} for use with lightkube client")
    client.create(namespace_obj)
    try:
        yield client, namespace
    finally:
        log.info(f"Deleting namespace {namespace} for use with lightkube client")
        client.delete(Namespace, namespace)


@pytest.fixture(scope="module")
def kubectl(ops_test, charmed_kubernetes):
    """Supports running kubectl exec commands."""

    KubeCtl = Union[str, Tuple[int, str, str]]

    async def f(*args, **kwargs) -> KubeCtl:
        """Actual callable returned by the fixture.
        :returns: if kwargs[check] is True or undefined, stdout is returned
                  if kwargs[check] is False, Tuple[rc, stdout, stderr] is returned
        """
        cmd = ["kubectl", "--kubeconfig", str(charmed_kubernetes.kubeconfig)] + list(
            args
        )
        check = kwargs["check"] = kwargs.get("check", True)
        rc, stdout, stderr = await ops_test.run(*cmd, **kwargs)
        if not check:
            return rc, stdout, stderr
        return stdout

    return f


@pytest.fixture(scope="module")
def kubectl_exec(kubectl):
    async def f(name: str, namespace: str, cmd: str, **kwds):
        shcmd = f'exec {name} -n {namespace} -- sh -c "{cmd}"'
        return await kubectl(*shlex.split(shcmd), **kwds)

    return f


@pytest_asyncio.fixture(scope="module")
async def k8s_model(ops_test: OpsTest, charmed_kubernetes):
    model_alias = "k8s-model"
    log.info("Creating k8s model ...")
    try:
        config = type.__call__(Configuration)
        k8s_config.load_config(
            client_configuration=config, config_file=str(charmed_kubernetes.kubeconfig)
        )
        cloud_name = ops_test.request.config.getoption("--k8s-cloud")
        k8s_cloud = await ops_test.add_k8s(
            cloud_name, kubeconfig=config, skip_storage=False
        )
        k8s_model = await ops_test.track_model(
            model_alias, cloud_name=k8s_cloud, keep=ops_test.ModelKeep.NEVER
        )
        yield k8s_model, model_alias
    finally:
        await ops_test.forget_model(model_alias, timeout=10 * 60, allow_failure=True)


@pytest.fixture()
def kube_ovn_subnet(k8s_client):
    client, _ = k8s_client
    log.info("Creating Kube-OVN subnet")
    path = Path("tests/data/test_subnet.yaml")
    resources = []
    for rsc in codecs.load_all_yaml(path.read_text()):
        resources.append(client.create(rsc))
    try:
        yield
    finally:
        log.info("Deleting Kube-OVN subnet")
        for rsc in reversed(resources):
            client.delete(
                type(rsc), rsc.metadata.name, namespace=rsc.metadata.namespace
            )
        log.info("Removed Kube-OVN subnet")


@pytest_asyncio.fixture()
async def kube_ovn_nad(ops_test, kube_ovn_subnet, k8s_model):
    log.info("Configuring Multus Charm with Kube-OVN NAD")
    _, k8s_alias = k8s_model
    with ops_test.model_context(k8s_alias) as model:
        multus_app = model.applications["multus"]
        original = (await multus_app.get_config())["network-attachment-definitions"][
            "value"
        ]
        path = Path.cwd() / "tests/data/kube_ovn_nad.yaml"
        try:
            await multus_app.set_config(
                {"network-attachment-definitions": path.read_text()}
            )
            await model.wait_for_idle(status="active", timeout=60 * 5)
            yield
        finally:
            log.info("Restoring Kube-OVN NAD configuration")
            await multus_app.set_config({"network-attachment-definitions": original})
            await model.wait_for_idle(status="active", timeout=60 * 5)


@pytest.fixture()
def multinic_pod(k8s_client, kube_ovn_nad):
    log.info("Creating Test Pod")
    client, _ = k8s_client
    path = Path.cwd() / "tests/data/multinic_pod.yaml"
    resources = []
    for rsc in codecs.load_all_yaml(path.read_text()):
        resources.append(client.create(rsc))
    try:
        client.wait(Pod, "multinicpod", for_conditions=["Ready"], namespace="default")
        yield client.get(Pod, "multinicpod", namespace="default")
    finally:
        log.info("Deleting Test Pod")
        for rsc in reversed(resources):
            client.delete(
                type(rsc), rsc.metadata.name, namespace=rsc.metadata.namespace
            )
        log.info("Removed Test Pod")


@pytest_asyncio.fixture()
async def migration_network(ops_test, k8s_client, k8s_model, kubectl):
    """Keep the secondary subnet distinct from the model's primary network."""
    if ops_test.request.config.option.model:
        pytest.skip("CNI migration requires a disposable test model")
    client, _ = k8s_client
    data = Path("tests/data")
    subnet = next(
        iter(codecs.load_all_yaml((data / "migration_subnet.yaml").read_text()))
    )
    _, alias = k8s_model
    with ops_test.model_context(alias) as model:
        app = model.applications["multus"]
        original = (await app.get_config())["network-attachment-definitions"]["value"]
        client.create(subnet)
        try:
            await app.set_config(
                {
                    "network-attachment-definitions": (
                        data / "migration_nad.yaml"
                    ).read_text()
                }
            )
            await model.wait_for_idle(status="active", timeout=60 * 5)
            yield "default/migrationnet"
        finally:
            try:
                await app.set_config({"network-attachment-definitions": original})
                await model.wait_for_idle(status="active", timeout=60 * 5)
            finally:
                client.delete(type(subnet), subnet.metadata.name)
                await kubectl(
                    "wait",
                    "--for=delete",
                    f"subnets.kubeovn.io/{subnet.metadata.name}",
                    "--timeout=180s",
                )


@pytest_asyncio.fixture()
async def node_cni(ops_test, k8s_client, k8s_model, kubectl, migration_network):
    """Observe and reversibly patch CNI files only on newly deployed test nodes."""
    if ops_test.request.config.option.model:
        pytest.skip("CNI migration mutates nodes and requires a disposable test model")
    client, namespace = k8s_client
    _, k8s_alias = k8s_model
    pods = json.loads(
        await kubectl(
            "get", "pods", "-n", "kube-system", "-l", "app=multus", "-o", "json"
        )
    )["items"]
    nodes = sorted({pod["spec"]["nodeName"] for pod in pods})
    assert nodes, "Multus has no running node pods"
    observers, originals = {}, {}
    cni = NodeCNI(kubectl, namespace, observers, originals)
    with ops_test.model_context(k8s_alias) as model:
        multus_app = model.applications["multus"]
        original_release = (await multus_app.get_config())["release"]["value"]
        try:
            for index, node in enumerate(nodes):
                name = f"cni-observer-{index}"
                observers[node] = name
                client.create(
                    Pod.from_dict(
                        {
                            "apiVersion": "v1",
                            "kind": "Pod",
                            "metadata": {"name": name, "namespace": namespace},
                            "spec": {
                                "nodeName": node,
                                "hostNetwork": True,
                                "dnsPolicy": "ClusterFirstWithHostNet",
                                "automountServiceAccountToken": False,
                                "tolerations": [{"operator": "Exists"}],
                                "containers": [
                                    {
                                        "name": "observer",
                                        "image": (
                                            "docker.io/ubuntu/python:3.12-24.04_stable@sha256:"
                                            "a5d62cd654c7e51cccba6796022406e9"
                                            "fd81e1290ac18a773d9f0f97e8e0df1e"
                                        ),
                                        "command": [
                                            "/usr/bin/python3",
                                            "-c",
                                            "import time; time.sleep(86400)",
                                        ],
                                        "securityContext": {
                                            "runAsUser": 0,
                                            "privileged": True,
                                        },
                                        "volumeMounts": [
                                            {
                                                "name": "cni",
                                                "mountPath": "/host/etc/cni/net.d",
                                            }
                                        ],
                                    }
                                ],
                                "volumes": [
                                    {
                                        "name": "cni",
                                        "hostPath": {
                                            "path": "/etc/cni/net.d",
                                            "type": "Directory",
                                        },
                                    }
                                ],
                            },
                        }
                    )
                )
                await kubectl(
                    "wait",
                    "-n",
                    namespace,
                    f"pod/{name}",
                    "--for=condition=Ready",
                    "--timeout=180s",
                )
                originals[node] = await cni.snapshot(node)
                assert "00-multus.conf" in originals[node], node
                assert "00-multus.conflist" not in originals[node], node
            cni.expected = {
                node: dict(snapshot) for node, snapshot in originals.items()
            }
            yield cni
        finally:
            # Restore the primary format before v3 starts; restore generated files
            # only after its rollout has removed the newer migration sidecar.
            try:
                try:
                    await cni.restore_primaries()
                finally:
                    await multus_app.set_config({"release": original_release})
                await model.wait_for_idle(status="active", timeout=60 * 5)
                await kubectl(
                    "rollout",
                    "status",
                    "daemonset/kube-multus-ds",
                    "-n",
                    "kube-system",
                    "--timeout=300s",
                )
            finally:
                try:
                    await cni.restore()
                finally:
                    if observers:
                        await kubectl(
                            "delete",
                            "pods",
                            "-n",
                            namespace,
                            *observers.values(),
                            "--ignore-not-found",
                            "--timeout=180s",
                        )
