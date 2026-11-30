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
multus_names = ('00-multus.conf', '00-multus.conflist')
operation = sys.argv[1]
payload = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}

def config_paths():
    paths = list(root.glob('*.conf')) + list(root.glob('*.conflist'))
    if backup_root.exists() or backup_root.is_symlink():
        assert stat.S_ISDIR(backup_root.lstat().st_mode), 'Unsafe backup directory'
        for directory, children, files in os.walk(backup_root, followlinks=False):
            for child in children:
                path = Path(directory) / child
                assert stat.S_ISDIR(path.lstat().st_mode), f'Unsafe backup directory: {path}'
            paths.extend(Path(directory) / name for name in files)
    return sorted(paths)

def identity(info):
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
        info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    )

def unchanged(path, info):
    assert identity(path.lstat()) == identity(info), f'CNI entry changed: {path}'

def primary_target(path, target):
    assert path.parent == root and path.name not in multus_names, path
    assert path.suffix in ('.conf', '.conflist'), path
    assert target and target not in ('.', '..') and '/' not in target, target
    assert target not in multus_names, f'Primary alias points to Multus: {path}'
    return root / target

def read_file(path, identities=False):
    info = path.lstat()
    link_info = info if stat.S_ISLNK(info.st_mode) else None
    target = primary_target(path, os.readlink(path)) if link_info else path
    if link_info is not None:
        info = target.lstat()
    assert stat.S_ISREG(info.st_mode), f'Not a regular CNI target: {target}'
    fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        assert identity(os.fstat(stream.fileno())) == identity(info), target
        content = stream.read()
        assert identity(os.fstat(stream.fileno())) == identity(info), target
    unchanged(target, info)
    entry = {
        'content': base64.b64encode(content).decode(),
        'mode': stat.S_IMODE(info.st_mode),
        'uid': info.st_uid,
        'gid': info.st_gid,
    }
    if link_info is not None:
        unchanged(path, link_info)
        assert os.readlink(path) == target.name, path
        entry['symlink'] = {
            'target': target.name,
            'mode': stat.S_IMODE(link_info.st_mode),
            'uid': link_info.st_uid,
            'gid': link_info.st_gid,
        }
    unchanged(target, info)
    return (entry, info, link_info) if identities else entry

def snapshot():
    entries = {str(path.relative_to(root)): read_file(path) for path in config_paths()}
    for name, entry in list(entries.items()):
        if 'symlink' not in entry:
            continue
        target = entry['symlink']['target']
        target_entry = read_file(root / target)
        assert 'symlink' not in target_entry, f'Chained CNI alias: {name}'
        expected = {key: value for key, value in entry.items() if key != 'symlink'}
        assert target_entry == expected, name
        if target in entries:
            assert entries[target] == target_entry, f'CNI target changed during snapshot: {target}'
        entries[target] = target_entry
    return entries

def write_file(path, entry, before=None, restore=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    link = entry.get('symlink')
    target = primary_target(path, link['target']) if link else path
    link_info = None
    if path.exists() or path.is_symlink():
        current, target_info, link_info = read_file(path, identities=True)
        if before is not None:
            assert current == before, f'CNI entry changed before write: {path}'
        if current == entry:
            return
        if link is not None:
            assert current.get('symlink', {}).get('target') == link['target'], path
            assert restore or current['symlink'] == link, path
        else:
            assert 'symlink' not in current, f'Refusing to replace CNI alias: {path}'
    else:
        assert restore, f'Missing CNI entry: {path}'
        try:
            target_info = target.lstat()
        except FileNotFoundError:
            target_info = None
    if link is not None:
        assert link['mode'] == 0o777, f'Unsupported CNI symlink mode: {path}'
    if target_info is None:
        assert restore, target
    else:
        assert stat.S_ISREG(target_info.st_mode), f'Not a regular CNI target: {target}'
    fd, temporary = tempfile.mkstemp(prefix='.integration-', dir=target.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(base64.b64decode(entry['content']))
            stream.flush()
            os.fchown(stream.fileno(), entry['uid'], entry['gid'])
            os.fchmod(stream.fileno(), entry['mode'])
            os.fsync(stream.fileno())
        if target_info is not None:
            unchanged(target, target_info)
        else:
            assert not target.exists() and not target.is_symlink(), target
        if link_info is not None:
            unchanged(path, link_info)
            assert os.readlink(path) == target.name, path
        os.replace(temporary, target)
        if link is not None:
            if link_info is None:
                os.symlink(link['target'], path)
            else:
                unchanged(path, link_info)
            if path.lstat().st_uid != link['uid'] or path.lstat().st_gid != link['gid']:
                os.chown(path, link['uid'], link['gid'], follow_symlinks=False)
        assert read_file(path) == entry, path
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)

if operation == 'snapshot':
    print(json.dumps(snapshot()))
elif operation == 'write':
    path = root / payload['name']
    assert path.parent == root
    write_file(
        path, payload['entry'], before=payload['before'],
        restore=payload.get('restore', False),
    )
elif operation == 'restore':
    # Remove only generated Multus files and test-created migration backups.
    # Other primary CNI files are restored byte-for-byte, never removed.
    for path in config_paths():
        name = str(path.relative_to(root))
        generated = name in multus_names
        if name not in payload and (generated or backup_root in path.parents):
            read_file(path)
            path.unlink()
    # Restore regular targets before their aliases, including non-CNI-suffixed targets.
    for name, entry in sorted(payload.items(), key=lambda item: 'symlink' in item[1]):
        write_file(root / name, entry, restore=True)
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
        if not name.endswith((".conf", ".conflist")):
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
            assert snapshot[name] == self.expected[node][name], (node, name)
            await self.command(
                node, "write", {"name": name, "entry": entry, "before": snapshot[name]}
            )
            self._expect_primary(node, name, entry)

    def _expect_primary(self, node, name, entry):
        """Keep the resolved bytes and metadata identical for a target and its aliases."""
        target = entry.get("symlink", {}).get("target", name)
        for candidate, previous in self.expected[node].items():
            if "/" in candidate:
                continue
            if previous.get("symlink", {}).get("target", candidate) == target:
                self.expected[node][candidate] = {
                    **previous,
                    **{key: entry[key] for key in ("content", "mode", "uid", "gid")},
                }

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
            current = await self.snapshot(node)
            await self.command(
                node,
                "write",
                {
                    "name": name,
                    "entry": snapshot[name],
                    "before": current.get(name),
                    "restore": True,
                },
            )
            self._expect_primary(node, name, snapshot[name])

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
