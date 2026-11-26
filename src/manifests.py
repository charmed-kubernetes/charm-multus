import hashlib
from pathlib import Path
from typing import Dict

from lightkube.models.core_v1 import (
    Capabilities,
    ConfigMapVolumeSource,
    Container,
    ExecAction,
    KeyToPath,
    Probe,
    ResourceRequirements,
    SecurityContext,
    Volume,
    VolumeMount,
)
from ops.manifests import ConfigRegistry, ManifestLabel, Manifests, Patch

MIGRATION_IMAGE = (
    "docker.io/ubuntu/python:3.12-24.04_stable@"
    "sha256:a5d62cd654c7e51cccba6796022406e9fd81e1290ac18a773d9f0f97e8e0df1e"
)
MIGRATION_SCRIPT = Path(__file__).with_name("cni_migration.py")
MIGRATION_PATH = "/opt/multus-migration/cni_migration.py"


class PatchCNIConfigMigration(Patch):
    """Migrate a proven stale node config with a matching modern replacement."""

    def __call__(self, obj):
        # These are the selectors covered by the former forward-migration guide.
        if self.manifests.current_release not in {"v4.2.4", "v4.3.2"}:
            return
        if obj.kind == "ConfigMap" and obj.metadata.name == "multus-cni-config":
            obj.data["cni-migration.py"] = MIGRATION_SCRIPT.read_text()
        elif obj.kind == "DaemonSet" and obj.metadata.name == "kube-multus-ds":
            template = obj.spec.template
            annotations = template.metadata.annotations or {}
            annotations["juju.is/cni-migration-hash"] = hashlib.sha256(
                MIGRATION_SCRIPT.read_bytes()
            ).hexdigest()
            template.metadata.annotations = annotations
            if self.manifests.current_release == "v4.3.2":
                for container in template.spec.containers:
                    if container.name == "kube-multus":
                        container.args = [*container.args, "--force-config-watch"]
            template.spec.volumes.append(
                Volume(
                    name="multus-cni-migration",
                    configMap=ConfigMapVolumeSource(
                        name="multus-cni-config",
                        defaultMode=0o444,
                        items=[
                            KeyToPath(key="cni-migration.py", path="cni_migration.py")
                        ],
                    ),
                )
            )
            template.spec.containers.append(
                Container(
                    name="cni-config-migration",
                    image=MIGRATION_IMAGE,
                    command=["/usr/bin/python3", MIGRATION_PATH],
                    volumeMounts=[
                        VolumeMount(name="cni", mountPath="/host/etc/cni/net.d"),
                        VolumeMount(
                            name="multus-cni-migration",
                            mountPath="/opt/multus-migration",
                            readOnly=True,
                        ),
                    ],
                    resources=ResourceRequirements(
                        requests={"cpu": "10m", "memory": "32Mi"},
                        limits={"cpu": "100m", "memory": "64Mi"},
                    ),
                    securityContext=SecurityContext(
                        allowPrivilegeEscalation=False,
                        capabilities=Capabilities(drop=["ALL"]),
                        privileged=False,
                        readOnlyRootFilesystem=True,
                        runAsUser=0,
                    ),
                    readinessProbe=Probe(
                        exec=ExecAction(
                            command=["/usr/bin/python3", MIGRATION_PATH, "--check"]
                        ),
                        periodSeconds=5,
                        timeoutSeconds=3,
                    ),
                )
            )


class MultusManifests(Manifests):
    def __init__(self, charm, charm_config):
        manipulations = [
            ManifestLabel(self),
            PatchCNIConfigMigration(self),
            ConfigRegistry(self),
        ]

        super().__init__("multus", charm.model, "upstream/multus", manipulations)
        self.charm_config = charm_config

    @property
    def config(self) -> Dict:
        """Returns config mapped from charm config and joined relations."""
        config = dict(**self.charm_config)

        for key, value in dict(**config).items():
            if value == "" or value is None:
                del config[key]

        config["release"] = config.pop("release", None)
        return config
