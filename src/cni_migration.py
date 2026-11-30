# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Conservatively retire the obsolete Multus .conf after a proven forward upgrade.

Primary CNI files may use one same-directory basename symlink to a regular file;
both identities are revalidated. Generated Multus configs must be regular files.

Only the old file is moved. CNI producers do not share a lock with this helper.
Snapshots are checked before and after rename. On an observed race, restoration
is attempted without overwriting a producer's new source; the backup is retained.
This is not an atomic comparison and swap: changes after the final observation
remain outside this boundary.
"""

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import json
import logging
import math
import os
import re
import signal
import stat
import time
import uuid

OLD_CONFIG = "00-multus.conf"
NEW_CONFIG = "00-multus.conflist"
BACKUP_DIRECTORY = ".multus-backups"
DEFAULT_DIRECTORY = "/host/etc/cni/net.d"
POLL_SECONDS = 5
LOG = logging.getLogger(__name__)
_VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", re.ASCII)


class _UnsafeConfig(ValueError):
    """A configuration is incomplete, untrusted, or changed while being read."""


@dataclass(frozen=True)
class _Snapshot:
    signature: tuple
    data: bytes
    config: dict
    target: tuple = None


@dataclass(frozen=True)
class _State:
    names: tuple
    files: dict
    pending: bool


def _signature(info):
    # Reading may update atime, which is deliberately not part of this identity.
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


@contextmanager
def _open_directory(path, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise _UnsafeConfig("duplicate JSON key")
        value[key] = item
    return value


def _reject_constant(value):
    raise _UnsafeConfig("non-JSON numeric constant: " + value)


def _finite_float(value):
    result = float(value)
    if not math.isfinite(result):
        raise _UnsafeConfig("non-finite JSON number")
    return result


def _read_file(directory, name):
    entry = os.stat(name, dir_fd=directory, follow_symlinks=False)
    target = None
    if stat.S_ISLNK(entry.st_mode):
        if name in (OLD_CONFIG, NEW_CONFIG):
            raise _UnsafeConfig("symlinked Multus configuration: " + name)
        target = os.readlink(name, dir_fd=directory)
        # CK's primary alias is a single basename, never a path or another link.
        if target in (".", "..", OLD_CONFIG, NEW_CONFIG) or "/" in target:
            raise _UnsafeConfig("unsafe primary CNI symlink: " + name)
    # NONBLOCK prevents a concurrently substituted FIFO from blocking the loop.
    fd = os.open(
        target if target is not None else name,
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
        dir_fd=directory,
    )
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise _UnsafeConfig("not a regular CNI file: " + name)
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read()
        after = os.fstat(fd)
        current = os.stat(
            target if target is not None else name,
            dir_fd=directory,
            follow_symlinks=False,
        )
        if _signature(before) != _signature(after) or _signature(after) != _signature(
            current
        ):
            raise _UnsafeConfig("CNI file changed during read: " + name)
        current_entry = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if _signature(current_entry) != _signature(entry):
            raise _UnsafeConfig("CNI entry changed during read: " + name)
    finally:
        os.close(fd)
    # Explicit UTF-8 and strict decoding reject partial, non-standard JSON too.
    value = json.loads(
        data.decode("utf-8"),
        object_pairs_hook=_unique_object,
        parse_constant=_reject_constant,
        parse_float=_finite_float,
    )
    if not isinstance(value, dict):
        raise _UnsafeConfig("CNI configuration is not an object: " + name)
    return _Snapshot(
        _signature(entry),
        data,
        value,
        (target, _signature(after)) if target is not None else None,
    )


def _version(config):
    value = config.get("cniVersion")
    match = _VERSION.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise _UnsafeConfig("invalid cniVersion")
    return tuple(int(part) for part in match.groups())


def _plugin(config):
    if not isinstance(config, dict):
        raise _UnsafeConfig("CNI plugin is not an object")
    value = config.get("type")
    if not isinstance(value, str) or not value.strip():
        raise _UnsafeConfig("missing CNI plugin type")
    return value


def _config(config, conflist):
    version = _version(config)
    name = config.get("name")
    if not isinstance(name, str) or not name.strip():
        raise _UnsafeConfig("missing CNI network name")
    if conflist:
        plugins = config.get("plugins")
        if not isinstance(plugins, list) or not plugins:
            raise _UnsafeConfig("missing CNI plugin list")
        types = [_plugin(plugin) for plugin in plugins]
    else:
        types = [_plugin(config)]
    return version, types


def _active_names(directory):
    return tuple(
        sorted(
            name
            for name in os.listdir(directory)
            if name.endswith((".conf", ".conflist"))
        )
    )


def _inspect(directory):
    names = _active_names(directory)
    old_present = OLD_CONFIG in names
    if not names or names[0] not in (OLD_CONFIG, NEW_CONFIG):
        raise _UnsafeConfig("another CNI configuration shadows Multus")

    files = {}
    if old_present:
        files[OLD_CONFIG] = _read_file(directory, OLD_CONFIG)
        _, old_types = _config(files[OLD_CONFIG].config, False)
        if old_types != ["multus"]:
            raise _UnsafeConfig("old configuration is not Multus")

    primary = None
    primary_version = None
    for name in names:
        if name in (OLD_CONFIG, NEW_CONFIG):
            continue
        snapshot = _read_file(directory, name)
        files[name] = snapshot
        version, types = _config(snapshot.config, name.endswith(".conflist"))
        if snapshot.target is not None and any(
            plugin in ("multus", "multus-shim") for plugin in types
        ):
            raise _UnsafeConfig("symlinked configuration is not a primary CNI: " + name)
        if "multus" not in types and "multus-shim" not in types and primary is None:
            primary = snapshot.config
            primary_version = version
    if primary is None:
        raise _UnsafeConfig("no valid primary CNI configuration")
    if primary_version < (1, 0, 0):
        # A rollback leaves a .conflist behind; it is not evidence of staleness.
        if not old_present:
            raise _UnsafeConfig("legacy primary has no current Multus config")
        _check_delegates(files[OLD_CONFIG].config.get("delegates"), primary)
        return _State(names, files, False)

    replacement = _read_file(directory, NEW_CONFIG)
    files[NEW_CONFIG] = replacement
    version, types = _config(replacement.config, True)
    if version < (1, 0, 0) or types[0] != "multus":
        raise _UnsafeConfig("replacement is not a modern Multus conflist")
    delegates = replacement.config["plugins"][0].get("delegates")
    _check_delegates(delegates, primary)
    return _State(names, files, old_present)


def _same_json(left, right):
    if isinstance(left, dict):
        if not isinstance(right, dict) or left.keys() != right.keys():
            return False
        return all(_same_json(value, right[key]) for key, value in left.items())
    if isinstance(left, list):
        if not isinstance(right, list) or len(left) != len(right):
            return False
        return all(_same_json(a, b) for a, b in zip(left, right))
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    return left == right


def _check_delegates(delegates, primary):
    # Go re-marshals 1.0 as 1, but booleans are never equal to JSON numbers.
    if not isinstance(delegates, list):
        raise _UnsafeConfig("configuration does not have exactly one primary delegate")
    if len(delegates) != 1 or not isinstance(delegates[0], dict):
        raise _UnsafeConfig("configuration does not have exactly one primary delegate")
    if not _same_json(delegates[0], primary):
        raise _UnsafeConfig("delegates do not match the current primary")


def _unchanged(directory, state):
    if _active_names(directory) != state.names:
        raise _UnsafeConfig("active CNI file set changed")
    for name, snapshot in state.files.items():
        if _read_file(directory, name) != snapshot:
            raise _UnsafeConfig("CNI file changed during validation: " + name)
    if _active_names(directory) != state.names:
        raise _UnsafeConfig("active CNI file set changed during validation")
    for name, snapshot in state.files.items():
        current = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if _signature(current) != snapshot.signature:
            raise _UnsafeConfig("CNI file changed during validation: " + name)
        if snapshot.target is not None:
            target, signature = snapshot.target
            current_target = os.stat(target, dir_fd=directory, follow_symlinks=False)
            if _signature(current_target) != signature:
                raise _UnsafeConfig(
                    "primary CNI target changed during validation: " + name
                )


def _same_directory(path, directory, parent=None):
    current = os.stat(path, dir_fd=parent, follow_symlinks=False)
    opened = os.fstat(directory)
    if not stat.S_ISDIR(current.st_mode) or (current.st_dev, current.st_ino) != (
        opened.st_dev,
        opened.st_ino,
    ):
        raise _UnsafeConfig("CNI or backup directory changed")


def _validate_move(directory, destination, state):
    moved = _read_file(destination, OLD_CONFIG)
    original = state.files[OLD_CONFIG]
    # Rename can update ctime; inode, mode, size, mtime and bytes must match.
    if moved.signature[:-1] != original.signature[:-1] or moved.data != original.data:
        raise _UnsafeConfig("moved configuration changed at rename time")
    remaining = _State(
        tuple(name for name in state.names if name != OLD_CONFIG),
        {
            name: snapshot
            for name, snapshot in state.files.items()
            if name != OLD_CONFIG
        },
        False,
    )
    _unchanged(directory, remaining)
    current = os.stat(OLD_CONFIG, dir_fd=destination, follow_symlinks=False)
    if _signature(current) != moved.signature:
        raise _UnsafeConfig("moved backup changed during post-rename validation")


def _restore_if_absent(directory, destination):
    # Keep the backup in every case. A hard link restores the moved bytes only
    # if no producer has installed a new source; unlike rename it never clobbers.
    try:
        info = os.stat(OLD_CONFIG, dir_fd=destination, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise _UnsafeConfig("backup is no longer a regular file")
        os.link(
            OLD_CONFIG,
            OLD_CONFIG,
            src_dir_fd=destination,
            dst_dir_fd=directory,
            follow_symlinks=False,
        )
        return True
    except (OSError, ValueError) as exc:
        LOG.warning("Cannot restore raced CNI config without overwriting: %s", exc)
        return False


def _readiness_error(directory):
    try:
        with _open_directory(directory) as fd:
            state = _inspect(fd)
            _unchanged(fd, state)
            _same_directory(directory, fd)
            if state.pending:
                return "verified stale 00-multus.conf is awaiting backup"
            return None
    except (OSError, ValueError, UnicodeError, RecursionError) as exc:
        return str(exc)


def migration_ready(directory=DEFAULT_DIRECTORY):
    """Read-only readiness: an unsafe or pending forward migration is not ready."""
    return _readiness_error(directory) is None


def migrate_cni_config(directory=DEFAULT_DIRECTORY):
    """Atomically back up only a proven-stale old config; otherwise leave it alone."""
    try:
        with _open_directory(directory) as fd:
            state = _inspect(fd)
            if not state.pending:
                return False
            _unchanged(fd, state)
            _same_directory(directory, fd)
            try:
                os.mkdir(BACKUP_DIRECTORY, mode=0o700, dir_fd=fd)
            except FileExistsError:
                pass
            with _open_directory(BACKUP_DIRECTORY, fd) as backups:
                # An exclusively created directory makes rename's destination
                # unique without ever replacing an existing backup or placeholder.
                while True:
                    unique = uuid.uuid4().hex
                    try:
                        os.mkdir(unique, mode=0o700, dir_fd=backups)
                        break
                    except FileExistsError:
                        continue
                moved = False
                try:
                    with _open_directory(unique, backups) as destination:
                        _unchanged(fd, state)
                        _same_directory(directory, fd)
                        _same_directory(BACKUP_DIRECTORY, backups, fd)
                        _same_directory(unique, destination, backups)
                        os.rename(
                            OLD_CONFIG,
                            OLD_CONFIG,
                            src_dir_fd=fd,
                            dst_dir_fd=destination,
                        )
                        moved = True
                        try:
                            _validate_move(fd, destination, state)
                            _same_directory(directory, fd)
                            _same_directory(BACKUP_DIRECTORY, backups, fd)
                            _same_directory(unique, destination, backups)
                        except (
                            OSError,
                            ValueError,
                            UnicodeError,
                            RecursionError,
                        ) as exc:
                            _restore_if_absent(fd, destination)
                            LOG.warning(
                                "CNI migration raced a producer; backup retained: %s",
                                exc,
                            )
                            return False
                finally:
                    if not moved:
                        os.rmdir(unique, dir_fd=backups)
            LOG.info(
                "Backed up stale %s under %s/%s", OLD_CONFIG, BACKUP_DIRECTORY, unique
            )
            return True
    except (OSError, ValueError, UnicodeError, RecursionError) as exc:
        LOG.debug("CNI migration deferred: %s", exc)
        return False


def main(argv=None):
    """Serve the node-side loop, or perform one read-only readiness probe."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", default=DEFAULT_DIRECTORY)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    if args.check:
        reason = _readiness_error(args.directory)
        if reason is not None:
            LOG.warning("CNI migration is not ready: %s", reason)
            return 1
        return 0
    stopping = False
    busy = True

    def request_stop(_signum, _frame):
        nonlocal stopping
        stopping = True
        # Finish filesystem validation/restoration; interrupt only idle sleep.
        if not busy:
            raise SystemExit(0)

    signal.signal(signal.SIGTERM, request_stop)
    previous_reason = None
    while not stopping:
        migrate_cni_config(args.directory)
        reason = _readiness_error(args.directory)
        if reason != previous_reason:
            if reason is not None:
                LOG.warning("CNI migration is not ready: %s", reason)
            else:
                LOG.info("CNI migration is ready")
            previous_reason = reason
        busy = False
        if not stopping:
            time.sleep(POLL_SECONDS)
        busy = True
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
