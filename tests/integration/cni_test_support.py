"""Read and restore node CNI files without invoking the migration helper."""

import asyncio
import base64
import json
import time

# Executed only inside host-network observer pods in the disposable test model.
NODE_CNI_SCRIPT = r"""
import base64
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

root = Path('/host/etc/cni/net.d')
backup_root = root / '.multus-backups'
operation = sys.argv[1]
payload = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}

def config_paths():
    paths = list(root.glob('*.conf')) + list(root.glob('*.conflist'))
    if backup_root.exists():
        paths.extend(path for path in backup_root.rglob('*') if path.is_file())
    return sorted(paths)

def read_file(path):
    info = path.lstat()
    assert stat.S_ISREG(info.st_mode), f'Not a regular CNI file: {path}'
    return {
        'content': base64.b64encode(path.read_bytes()).decode(),
        'mode': stat.S_IMODE(info.st_mode),
        'uid': info.st_uid,
        'gid': info.st_gid,
    }

def write_file(path, entry):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.integration-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(base64.b64decode(entry['content']))
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, entry['mode'])
        os.chown(temporary, entry['uid'], entry['gid'])
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)

if operation == 'snapshot':
    print(json.dumps({
        str(path.relative_to(root)): read_file(path) for path in config_paths()
    }))
elif operation == 'write':
    path = root / payload['name']
    assert path.parent == root
    write_file(path, payload['entry'])
elif operation == 'restore':
    # Remove only generated Multus files and test-created migration backups.
    # Other primary CNI files are restored byte-for-byte, never removed.
    for path in config_paths():
        name = str(path.relative_to(root))
        generated = name in ('00-multus.conf', '00-multus.conflist')
        if name not in payload and (generated or backup_root in path.parents):
            path.unlink()
    for name, entry in payload.items():
        write_file(root / name, entry)
    if backup_root.exists():
        directories = [path for path in backup_root.rglob('*') if path.is_dir()]
        for path in sorted(directories, key=lambda path: len(path.parts), reverse=True):
            if not any(path.iterdir()):
                path.rmdir()
        if not any(backup_root.iterdir()):
            backup_root.rmdir()
else:
    raise ValueError(operation)
"""


def contents(entry):
    return base64.b64decode(entry["content"])


def primary_config(snapshot):
    """Select the actual first primary network used by upstream autoconfig."""
    for name, entry in sorted(snapshot.items()):
        if "/" in name or name in ("00-multus.conf", "00-multus.conflist"):
            continue
        config = json.loads(contents(entry))
        plugins = config.get("plugins", [config])
        if any(plugin.get("type") == "multus" for plugin in plugins):
            continue
        assert any(
            plugin.get("type") == "kube-ovn" for plugin in plugins
        ), f"Expected the isolated model's Kube-OVN primary CNI, got {name}"
        return name, config
    raise AssertionError("No primary CNI configuration on test node")


class NodeCNI:
    def __init__(self, kubectl, namespace, observers, originals):
        self.kubectl = kubectl
        self.namespace = namespace
        self.observers = observers
        self.originals = originals
        self.expected = {node: dict(snapshot) for node, snapshot in originals.items()}

    async def command(self, node, operation, payload=None):
        args = [
            "exec",
            "-n",
            self.namespace,
            self.observers[node],
            "--",
            "/usr/bin/python3",
            "-c",
            NODE_CNI_SCRIPT,
            operation,
        ]
        if payload is not None:
            args.append(json.dumps(payload))
        return await self.kubectl(*args)

    async def snapshot(self, node):
        return json.loads(await self.command(node, "snapshot"))

    async def set_primary_version(self, version):
        for node in self.observers:
            snapshot = await self.snapshot(node)
            name, config = primary_config(snapshot)
            config["cniVersion"] = version
            entry = dict(snapshot[name])
            entry["content"] = base64.b64encode(
                (json.dumps(config, indent=2) + "\n").encode()
            ).decode()
            await self.command(node, "write", {"name": name, "entry": entry})
            self.expected[node][name] = entry

    async def wait_for(self, predicate, description, timeout=180):
        deadline = time.monotonic() + timeout
        pending = set(self.observers)
        while pending and time.monotonic() < deadline:
            for node in tuple(pending):
                if predicate(node, await self.snapshot(node)):
                    pending.remove(node)
            if pending:
                await asyncio.sleep(2)
        assert not pending, f"Timed out waiting for {description} on {sorted(pending)}"

    async def restore_primaries(self):
        for node, snapshot in self.originals.items():
            name, _ = primary_config(snapshot)
            await self.command(node, "write", {"name": name, "entry": snapshot[name]})
            self.expected[node][name] = snapshot[name]

    async def restore(self):
        # Attempt every node even if one fails, so a failed test does not leave
        # the other workers with a modified primary network configuration.
        results = await asyncio.gather(
            *(
                self.command(node, "restore", snapshot)
                for node, snapshot in self.originals.items()
            ),
            return_exceptions=True,
        )
        failures = [result for result in results if isinstance(result, BaseException)]
        assert not failures, f"Failed to restore node CNI files: {failures}"
        for node, original in self.originals.items():
            restored = await self.snapshot(node)
            assert restored == original, f"Node CNI restoration was incomplete: {node}"
