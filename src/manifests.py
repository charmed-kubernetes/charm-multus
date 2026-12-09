import re
from typing import Dict

from lightkube.models.core_v1 import Container, SecurityContext, VolumeMount
from ops.manifests import ConfigRegistry, ManifestLabel, Manifests, Patch

# v4 images are distroless; the v3.9.1 image provides rm.
STALE_CONF_CLEANUP_IMAGE = "ghcr.io/k8snetworkplumbingwg/multus-cni:v3.9.1"


class RemoveStaleMultusConf(Patch):
    """Remove the 3.x 00-multus.conf, which outranks the v4 00-multus.conflist."""

    def __call__(self, obj):
        if obj.kind != "DaemonSet":
            return
        version = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", self.manifests.current_release)
        if not version or tuple(map(int, version.groups())) < (4, 0, 2):
            return
        obj.spec.template.spec.initContainers.append(
            Container(
                name="remove-stale-multus-conf",
                image=STALE_CONF_CLEANUP_IMAGE,
                command=["rm", "-f", "/host/etc/cni/net.d/00-multus.conf"],
                securityContext=SecurityContext(privileged=True),
                volumeMounts=[VolumeMount(name="cni", mountPath="/host/etc/cni/net.d")],
            )
        )


class MultusManifests(Manifests):
    def __init__(self, charm, charm_config):
        manipulations = [
            ManifestLabel(self),
            RemoveStaleMultusConf(self),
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
