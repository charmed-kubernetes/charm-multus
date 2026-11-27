# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import copy
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

import cni_migration as migration

PRIMARY = "10-calico.conflist"


def _write(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _bytes(directory):
    return {
        str(path.relative_to(directory)): path.read_bytes()
        for path in directory.rglob("*")
        if path.is_file()
    }


def _consumer(directory):
    """Read what an alphabetical CNI config consumer would actually select."""
    files = sorted(
        path for path in directory.iterdir() if path.suffix in (".conf", ".conflist")
    )
    return files[0].name, _read(files[0])


@pytest.fixture
def cni_dir(tmp_path):
    primary = {
        "name": "k8s-pod-network",
        "cniVersion": "1.0.0",
        "plugins": [
            {"type": "calico", "datastore_type": "kubernetes"},
            {"type": "portmap", "capabilities": {"portMappings": True}},
        ],
    }
    old = {
        "name": "multus-cni-network",
        "cniVersion": "0.3.1",
        "type": "multus",
        "delegates": [{"name": "obsolete", "cniVersion": "0.3.1", "type": "bridge"}],
    }
    new = {
        "name": "multus-cni-network",
        "cniVersion": "1.0.0",
        "plugins": [
            {
                "type": "multus",
                "delegates": [primary],
                "kubeconfig": "/etc/cni/net.d/multus.d/kubeconfig",
            }
        ],
    }
    _write(tmp_path / PRIMARY, primary)
    _write(tmp_path / migration.OLD_CONFIG, old)
    _write(tmp_path / migration.NEW_CONFIG, new)
    return tmp_path


@pytest.fixture
def primary_alias(cni_dir):
    target = cni_dir / "01-kube-ovn.conflist"
    (cni_dir / PRIMARY).rename(target)
    alias = cni_dir / "01-default.conflist"
    alias.symlink_to(target.name)
    return alias, target


def _assert_refused(directory):
    before = _bytes(directory)
    assert not migration.migrate_cni_config(directory)
    assert not migration.migration_ready(directory)
    assert _bytes(directory) == before
    assert (directory / migration.OLD_CONFIG).exists()


def _replace_primary_entry(alias, target, component):
    if component == "rewrite":
        target.write_bytes(target.read_bytes() + b"\n")
        return
    replacement = alias.parent / "producer.tmp"
    if component == "link":
        replacement.symlink_to(os.readlink(alias))
        replacement.replace(alias)
    else:
        replacement.write_bytes(target.read_bytes())
        replacement.replace(target)


def test_forward_move_preserves_consumer_and_all_file_bytes(cni_dir):
    old = cni_dir / migration.OLD_CONFIG
    # Deliberately retain formatting, trailing whitespace, inode and file mode.
    old.write_bytes(b"  " + old.read_bytes() + b"\n\t")
    old.chmod(0o640)
    old_stat = old.stat()
    nad = cni_dir / "secondary-network.json"
    nad.write_bytes(b'{"type":"macvlan","name":"secondary"}\n')
    kubeconfig = cni_dir / "multus.d" / "kubeconfig"
    kubeconfig.parent.mkdir()
    kubeconfig.write_bytes(b"untouched Kubernetes credentials\n")
    before = _bytes(cni_dir)
    replacement = _read(cni_dir / migration.NEW_CONFIG)
    assert _consumer(cni_dir)[0] == migration.OLD_CONFIG

    # A validated but still pending move must not satisfy the readiness probe.
    assert not migration.migration_ready(cni_dir)
    assert not (cni_dir / migration.BACKUP_DIRECTORY).exists()
    assert migration.migrate_cni_config(cni_dir)

    assert not old.exists()
    assert _consumer(cni_dir) == (migration.NEW_CONFIG, replacement)
    backups = list((cni_dir / migration.BACKUP_DIRECTORY).rglob(migration.OLD_CONFIG))
    assert len(backups) == 1
    backup = backups[0]
    assert backup.read_bytes() == before[migration.OLD_CONFIG]
    assert backup.stat().st_ino == old_stat.st_ino
    assert backup.stat().st_mode == old_stat.st_mode
    after = _bytes(cni_dir)
    assert after.pop(str(backup.relative_to(cni_dir))) == before.pop(
        migration.OLD_CONFIG
    )
    assert after == before
    assert migration.migration_ready(cni_dir)


def test_idempotence_does_not_rewrite_or_create_another_backup(cni_dir):
    assert migration.migrate_cni_config(cni_dir)
    before = _bytes(cni_dir)
    directories = sorted(str(path) for path in cni_dir.rglob("*") if path.is_dir())
    assert not migration.migrate_cni_config(cni_dir)
    assert migration.migration_ready(cni_dir)
    assert _bytes(cni_dir) == before
    assert (
        sorted(str(path) for path in cni_dir.rglob("*") if path.is_dir()) == directories
    )


def test_existing_backup_and_uuid_collision_are_preserved(cni_dir, monkeypatch):
    previous = cni_dir / migration.BACKUP_DIRECTORY / "occupied"
    previous.mkdir(parents=True)
    backup = previous / migration.OLD_CONFIG
    backup.write_bytes(b"previous backup, never overwritten\n")
    identifiers = iter(["occupied", "fresh"])
    monkeypatch.setattr(
        migration.uuid, "uuid4", lambda: SimpleNamespace(hex=next(identifiers))
    )
    old_bytes = (cni_dir / migration.OLD_CONFIG).read_bytes()
    assert migration.migrate_cni_config(cni_dir)
    assert backup.read_bytes() == b"previous backup, never overwritten\n"
    assert (previous.parent / "fresh" / migration.OLD_CONFIG).read_bytes() == old_bytes


@pytest.mark.parametrize("version", ["1.0.0", "1.1.0", "2.0.0"])
def test_valid_modern_primary_conf_is_supported(cni_dir, version):
    primary = {"name": "primary", "cniVersion": version, "type": "bridge"}
    (cni_dir / PRIMARY).unlink()
    _write(cni_dir / "10-bridge.conf", primary)
    new = _read(cni_dir / migration.NEW_CONFIG)
    new["cniVersion"] = version
    new["plugins"][0]["delegates"] = [primary]
    _write(cni_dir / migration.NEW_CONFIG, new)
    assert migration.migrate_cni_config(cni_dir)
    assert _consumer(cni_dir)[0] == migration.NEW_CONFIG
    assert _read(cni_dir / "10-bridge.conf") == primary


def test_selects_alphabetical_primary_and_skips_other_multus_configs(cni_dir):
    extra_multus = {
        "name": "other-multus",
        "cniVersion": "1.0.0",
        "plugins": [{"type": "multus"}],
    }
    _write(cni_dir / "01-another-multus.conflist", extra_multus)
    _write(
        cni_dir / "02-another-multus.conf",
        {"name": "other-multus", "cniVersion": "0.3.1", "type": "multus"},
    )
    _write(
        cni_dir / "03-thick-multus.conf",
        {"name": "thick-multus", "cniVersion": "1.0.0", "type": "multus-shim"},
    )
    _write(
        cni_dir / "20-other.conf",
        {"name": "later", "cniVersion": "0.3.1", "type": "bridge"},
    )
    before = _bytes(cni_dir)
    assert migration.migrate_cni_config(cni_dir)
    assert (cni_dir / "03-thick-multus.conf").read_bytes() == before[
        "03-thick-multus.conf"
    ]
    for name in (
        PRIMARY,
        "01-another-multus.conflist",
        "02-another-multus.conf",
        "20-other.conf",
    ):
        assert (cni_dir / name).read_bytes() == before[name]


def test_wrong_alphabetical_primary_prevents_removing_active_old_config(cni_dir):
    _write(
        cni_dir / "05-first.conf",
        {"name": "first", "cniVersion": "1.0.0", "type": "bridge"},
    )
    _assert_refused(cni_dir)
    assert _consumer(cni_dir)[0] == migration.OLD_CONFIG


@pytest.mark.parametrize(
    "delegates", [None, False, {}, [], [False], [{"name": "stale"}]]
)
def test_malformed_or_stale_delegates_are_refused(cni_dir, delegates):
    replacement = _read(cni_dir / migration.NEW_CONFIG)
    replacement["plugins"][0]["delegates"] = delegates
    _write(cni_dir / migration.NEW_CONFIG, replacement)
    _assert_refused(cni_dir)


def test_multiple_or_missing_delegates_are_refused(cni_dir):
    replacement = _read(cni_dir / migration.NEW_CONFIG)
    primary = _read(cni_dir / PRIMARY)
    replacement["plugins"][0]["delegates"] = [primary, primary]
    _write(cni_dir / migration.NEW_CONFIG, replacement)
    _assert_refused(cni_dir)
    del replacement["plugins"][0]["delegates"]
    _write(cni_dir / migration.NEW_CONFIG, replacement)
    _assert_refused(cni_dir)


def test_boolean_delegate_must_not_compare_equal_to_numeric_primary(cni_dir):
    primary = _read(cni_dir / PRIMARY)
    primary["capabilities"] = {"example": 1}
    _write(cni_dir / PRIMARY, primary)
    replacement = _read(cni_dir / migration.NEW_CONFIG)
    delegate = copy.deepcopy(primary)
    delegate["capabilities"]["example"] = True
    assert delegate == primary  # The Python equality trap this guard must avoid.
    replacement["plugins"][0]["delegates"] = [delegate]
    _write(cni_dir / migration.NEW_CONFIG, replacement)
    _assert_refused(cni_dir)


def test_reformatted_equivalent_delegate_is_valid_without_rewriting(cni_dir):
    replacement = _read(cni_dir / migration.NEW_CONFIG)
    replacement["plugins"][0]["delegates"][0] = dict(
        reversed(list(_read(cni_dir / PRIMARY).items()))
    )
    (cni_dir / migration.NEW_CONFIG).write_text(
        json.dumps(replacement), encoding="utf-8"
    )
    preserved = (cni_dir / migration.NEW_CONFIG).read_bytes()
    assert migration.migrate_cni_config(cni_dir)
    assert (cni_dir / migration.NEW_CONFIG).read_bytes() == preserved


@pytest.mark.parametrize(
    "config",
    [
        {"name": "foreign", "cniVersion": "1.0.0", "type": "bridge"},
        {"type": "multus"},
        {"name": "multus", "cniVersion": "0.3.1", "type": ["multus"]},
    ],
)
def test_foreign_or_partial_old_config_is_never_removed(cni_dir, config):
    _write(cni_dir / migration.OLD_CONFIG, config)
    _assert_refused(cni_dir)


@pytest.mark.parametrize("name", [PRIMARY, migration.OLD_CONFIG, migration.NEW_CONFIG])
@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"{",
        b"null",
        b"[]",
        b"false",
        b"1",
        b"{}",
        b"\xff",
        b'{"name":"x","name":"duplicate"}',
        b'{"value":NaN}',
        b'{"value":Infinity}',
        b'{"value":1e999}',
    ],
)
def test_malformed_partial_or_non_object_files_are_never_removed(cni_dir, name, data):
    (cni_dir / name).write_bytes(data)
    _assert_refused(cni_dir)


@pytest.mark.parametrize(
    "version",
    [
        None,
        True,
        1,
        [],
        "",
        "1",
        "1.0",
        "1.0.0.0",
        "v1.0.0",
        "1.0.0-rc1",
        "01.0.0",
        "-1.0.0",
    ],
)
@pytest.mark.parametrize("name", [PRIMARY, migration.NEW_CONFIG])
def test_invalid_version_shapes_cannot_prove_safe_forward_migration(
    cni_dir, name, version
):
    config = _read(cni_dir / name)
    config["cniVersion"] = version
    _write(cni_dir / name, config)
    _assert_refused(cni_dir)


@pytest.mark.parametrize(
    "plugins",
    [
        None,
        {},
        [],
        [None],
        [False],
        [{}],
        [{"type": True}],
        [{"type": ""}],
        [{"type": "bridge"}],
    ],
)
def test_replacement_requires_real_multus_first_plugin(cni_dir, plugins):
    replacement = _read(cni_dir / migration.NEW_CONFIG)
    replacement["plugins"] = plugins
    _write(cni_dir / migration.NEW_CONFIG, replacement)
    _assert_refused(cni_dir)


def test_replacement_nonmodern_version_is_refused(cni_dir):
    replacement = _read(cni_dir / migration.NEW_CONFIG)
    replacement["cniVersion"] = "0.4.0"
    _write(cni_dir / migration.NEW_CONFIG, replacement)
    _assert_refused(cni_dir)


@pytest.mark.parametrize("name", [PRIMARY, migration.NEW_CONFIG])
def test_missing_primary_or_replacement_blocks_readiness_and_move(cni_dir, name):
    (cni_dir / name).unlink()
    _assert_refused(cni_dir)


@pytest.mark.parametrize("version", ["0.3.1", "0.4.0", "0.9.9"])
@pytest.mark.parametrize("replacement", ["valid", "missing", "malformed"])
def test_rollback_primary_preserves_old_config_and_needs_no_migration(
    cni_dir, version, replacement
):
    primary = _read(cni_dir / PRIMARY)
    primary["cniVersion"] = version
    _write(cni_dir / PRIMARY, primary)
    old = _read(cni_dir / migration.OLD_CONFIG)
    old["cniVersion"] = version
    old["delegates"] = [primary]
    _write(cni_dir / migration.OLD_CONFIG, old)
    new = cni_dir / migration.NEW_CONFIG
    if replacement == "missing":
        new.unlink()
    elif replacement == "malformed":
        new.write_bytes(b'{"incomplete":')
    before = _bytes(cni_dir)
    assert not migration.migrate_cni_config(cni_dir)
    assert migration.migration_ready(cni_dir)
    assert _bytes(cni_dir) == before
    assert _consumer(cni_dir)[0] == migration.OLD_CONFIG
    assert not (cni_dir / migration.BACKUP_DIRECTORY).exists()


def test_empty_directory_waits_for_native_entrypoint(tmp_path):
    assert not migration.migration_ready(tmp_path)
    assert not migration.migrate_cni_config(tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("name", [PRIMARY, migration.OLD_CONFIG, migration.NEW_CONFIG])
def test_symlinked_config_is_refused_and_target_is_untouched(
    cni_dir, tmp_path_factory, name
):
    target = tmp_path_factory.mktemp("outside-cni") / "target"
    target.write_bytes((cni_dir / name).read_bytes())
    (cni_dir / name).unlink()
    (cni_dir / name).symlink_to(target)
    before = target.read_bytes()
    _assert_refused(cni_dir)
    assert (cni_dir / name).is_symlink()
    assert target.read_bytes() == before


def test_primary_basename_symlink_preserves_alias_target_and_consumer(
    cni_dir, primary_alias
):
    alias, target = primary_alias
    target.write_bytes(b"  " + target.read_bytes() + b"\n\t")
    target.chmod(0o640)
    before_bytes = target.read_bytes()
    before = [path.lstat() for path in (alias, target)]
    replacement = _read(cni_dir / migration.NEW_CONFIG)
    assert not migration.migration_ready(cni_dir)

    assert migration.migrate_cni_config(cni_dir)

    assert migration.migration_ready(cni_dir)
    assert _consumer(cni_dir) == (migration.NEW_CONFIG, replacement)
    assert alias.is_symlink()
    assert os.readlink(alias) == target.name
    assert alias.read_bytes() == target.read_bytes() == before_bytes
    # Reading may update atime, but migration must not change either entry.
    for path, original in zip((alias, target), before):
        current = path.lstat()
        for attribute in (
            "st_dev",
            "st_ino",
            "st_mode",
            "st_uid",
            "st_gid",
            "st_size",
            "st_mtime_ns",
            "st_ctime_ns",
        ):
            assert getattr(current, attribute) == getattr(original, attribute)


def test_legacy_primary_alias_keeps_old_consumer_ready(cni_dir, primary_alias):
    alias, target = primary_alias
    primary = _read(target)
    primary["cniVersion"] = "0.4.0"
    _write(target, primary)
    old = _read(cni_dir / migration.OLD_CONFIG)
    old["delegates"] = [primary]
    _write(cni_dir / migration.OLD_CONFIG, old)
    before = _bytes(cni_dir)

    assert not migration.migrate_cni_config(cni_dir)
    assert migration.migration_ready(cni_dir)
    assert _consumer(cni_dir) == (migration.OLD_CONFIG, old)
    assert os.readlink(alias) == target.name
    assert _bytes(cni_dir) == before
    assert not (cni_dir / migration.BACKUP_DIRECTORY).exists()


@pytest.mark.parametrize(
    "kind", ["parent", "subdirectory", "chained", "dangling", "directory", "fifo"]
)
def test_unsafe_primary_alias_is_refused_without_touching_target(
    cni_dir, primary_alias, kind
):
    alias, target = primary_alias
    alias.unlink()
    if kind == "parent":
        link = "../" + cni_dir.name + "/" + target.name
    elif kind == "subdirectory":
        nested = cni_dir / "nested" / "primary"
        nested.parent.mkdir()
        nested.write_bytes(target.read_bytes())
        link = "nested/primary"
    elif kind == "chained":
        (cni_dir / "primary-link").symlink_to(target.name)
        link = "primary-link"
    elif kind == "dangling":
        link = "missing-primary"
    else:
        link = "nonregular-primary"
        if kind == "directory":
            (cni_dir / link).mkdir()
        else:
            os.mkfifo(cni_dir / link)
    alias.symlink_to(link)
    target_bytes = target.read_bytes()

    _assert_refused(cni_dir)

    assert _consumer(cni_dir)[0] == migration.OLD_CONFIG
    assert os.readlink(alias) == link
    assert target.read_bytes() == target_bytes


@pytest.mark.parametrize("name", [migration.OLD_CONFIG, migration.NEW_CONFIG])
def test_basename_symlinked_multus_config_is_still_refused(cni_dir, name):
    path = cni_dir / name
    target = cni_dir / "saved-multus.tmp"
    path.rename(target)
    path.symlink_to(target.name)
    before = target.read_bytes()

    _assert_refused(cni_dir)

    assert path.is_symlink()
    assert target.read_bytes() == before


@pytest.mark.parametrize("component", ["link", "target", "rewrite"])
@pytest.mark.parametrize("probe", [False, True])
def test_primary_alias_change_while_target_is_open_is_refused(
    cni_dir, primary_alias, monkeypatch, component, probe
):
    alias, target = primary_alias
    old = cni_dir / migration.OLD_CONFIG
    old_bytes = old.read_bytes()
    if probe:
        old.unlink()
    inode = target.stat().st_ino
    original_fstat = migration.os.fstat
    changed = False
    producer_files = None

    def replace_while_open(fd):
        nonlocal changed, producer_files
        info = original_fstat(fd)
        if info.st_ino == inode and not changed:
            changed = True
            _replace_primary_entry(alias, target, component)
            producer_files = _bytes(cni_dir)
        return info

    monkeypatch.setattr(migration.os, "fstat", replace_while_open)
    action = migration.migration_ready if probe else migration.migrate_cni_config
    assert not action(cni_dir)
    assert changed
    assert _bytes(cni_dir) == producer_files
    assert not (cni_dir / migration.BACKUP_DIRECTORY).exists()
    if not probe:
        assert old.read_bytes() == old_bytes
    assert _consumer(cni_dir)[0] == (
        migration.NEW_CONFIG if probe else migration.OLD_CONFIG
    )


@pytest.mark.parametrize("component", ["link", "target", "rewrite"])
@pytest.mark.parametrize("read_number", [1, 2])
@pytest.mark.parametrize("probe", [False, True])
def test_primary_alias_change_while_reading_later_config_is_refused(
    cni_dir, primary_alias, monkeypatch, component, read_number, probe
):
    alias, target = primary_alias
    old = cni_dir / migration.OLD_CONFIG
    old_bytes = old.read_bytes()
    if probe:
        old.unlink()
    original_read = migration._read_file
    reads = 0
    producer_files = None

    def read_then_replace(directory, filename):
        nonlocal reads, producer_files
        snapshot = original_read(directory, filename)
        if filename == migration.NEW_CONFIG:
            reads += 1
            if reads == read_number:
                _replace_primary_entry(alias, target, component)
                producer_files = _bytes(cni_dir)
        return snapshot

    monkeypatch.setattr(migration, "_read_file", read_then_replace)
    action = migration.migration_ready if probe else migration.migrate_cni_config
    assert not action(cni_dir)
    assert reads == read_number
    assert _bytes(cni_dir) == producer_files
    assert not (cni_dir / migration.BACKUP_DIRECTORY).exists()
    if not probe:
        assert old.read_bytes() == old_bytes
    assert _consumer(cni_dir)[0] == (
        migration.NEW_CONFIG if probe else migration.OLD_CONFIG
    )


@pytest.mark.parametrize("component", ["link", "target", "rewrite"])
def test_primary_alias_change_at_rename_restores_old_consumer(
    cni_dir, primary_alias, monkeypatch, component
):
    alias, target = primary_alias
    original_rename = migration.os.rename
    old = cni_dir / migration.OLD_CONFIG
    old_bytes = old.read_bytes()
    producer_bytes = None

    def replace_then_rename(*args, **kwargs):
        nonlocal producer_bytes
        _replace_primary_entry(alias, target, component)
        producer_bytes = target.read_bytes()
        original_rename(*args, **kwargs)

    monkeypatch.setattr(migration.os, "rename", replace_then_rename)
    assert not migration.migrate_cni_config(cni_dir)
    backups = list((cni_dir / migration.BACKUP_DIRECTORY).rglob(migration.OLD_CONFIG))
    assert len(backups) == 1
    assert old.read_bytes() == backups[0].read_bytes() == old_bytes
    assert old.stat().st_ino == backups[0].stat().st_ino
    assert _consumer(cni_dir)[0] == migration.OLD_CONFIG
    assert alias.is_symlink()
    assert os.readlink(alias) == target.name
    assert target.read_bytes() == producer_bytes
    assert not migration.migration_ready(cni_dir)


def test_symlinked_backup_directory_is_refused(cni_dir, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside-backups")
    prior = outside / migration.OLD_CONFIG
    prior.write_bytes(b"existing backup\n")
    (cni_dir / migration.BACKUP_DIRECTORY).symlink_to(outside, target_is_directory=True)
    before = _bytes(cni_dir)
    assert not migration.migrate_cni_config(cni_dir)
    assert not migration.migration_ready(cni_dir)
    assert _bytes(cni_dir) == before
    assert prior.read_bytes() == b"existing backup\n"
    assert list(outside.iterdir()) == [prior]


def test_symlinked_cni_directory_is_refused(cni_dir, tmp_path_factory):
    link = tmp_path_factory.mktemp("links") / "net.d"
    link.symlink_to(cni_dir, target_is_directory=True)
    before = _bytes(cni_dir)
    assert not migration.migrate_cni_config(link)
    assert not migration.migration_ready(link)
    assert _bytes(cni_dir) == before


@pytest.mark.parametrize("name", [PRIMARY, migration.OLD_CONFIG, migration.NEW_CONFIG])
@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_nonregular_config_is_refused_without_blocking(cni_dir, name, kind):
    path = cni_dir / name
    path.unlink()
    if kind == "directory":
        path.mkdir()
    else:
        os.mkfifo(path)
    old = cni_dir / migration.OLD_CONFIG
    original = old.read_bytes() if old.is_file() else None
    assert not migration.migrate_cni_config(cni_dir)
    assert not migration.migration_ready(cni_dir)
    if original is not None:
        assert old.read_bytes() == original
    assert path.exists()


@pytest.mark.parametrize("name", [PRIMARY, migration.OLD_CONFIG, migration.NEW_CONFIG])
@pytest.mark.parametrize("operation", ["rewrite", "replace", "symlink", "remove"])
def test_changes_after_initial_read_are_observed_and_refused(
    cni_dir, monkeypatch, name, operation
):
    original_read = migration._read_file
    path = cni_dir / name
    changed = False
    after_external_change = None

    def read_then_change(directory, filename):
        nonlocal changed, after_external_change
        snapshot = original_read(directory, filename)
        if filename == migration.NEW_CONFIG and not changed:
            changed = True
            if operation == "rewrite":
                path.write_bytes(path.read_bytes() + b"\n")
            elif operation == "replace":
                replacement = cni_dir / "replacement.tmp"
                replacement.write_bytes(path.read_bytes())
                replacement.replace(path)
            elif operation == "symlink":
                target = cni_dir / "saved.tmp"
                target.write_bytes(path.read_bytes())
                path.unlink()
                path.symlink_to(target)
            else:
                path.unlink()
            after_external_change = _bytes(cni_dir)
        return snapshot

    monkeypatch.setattr(migration, "_read_file", read_then_change)
    assert not migration.migrate_cni_config(cni_dir)
    assert changed
    assert not (cni_dir / migration.BACKUP_DIRECTORY).exists()
    assert _bytes(cni_dir) == after_external_change


def test_change_to_earlier_file_while_revalidating_later_file_is_refused(
    cni_dir, monkeypatch
):
    original_read = migration._read_file
    reads = 0
    old = cni_dir / migration.OLD_CONFIG
    original_old = old.read_bytes()

    def read_then_change(directory, filename):
        nonlocal reads
        snapshot = original_read(directory, filename)
        if filename == migration.NEW_CONFIG:
            reads += 1
            if reads == 2:
                old.write_bytes(original_old + b"\n")
        return snapshot

    monkeypatch.setattr(migration, "_read_file", read_then_change)
    assert not migration.migrate_cni_config(cni_dir)
    assert old.read_bytes() == original_old + b"\n"
    assert not (cni_dir / migration.BACKUP_DIRECTORY).exists()


@pytest.mark.parametrize("change", ["new-primary", "removed-primary"])
def test_primary_file_set_change_is_refused(cni_dir, monkeypatch, change):
    original_read = migration._read_file
    changed = False
    old_bytes = (cni_dir / migration.OLD_CONFIG).read_bytes()

    def read_then_change(directory, filename):
        nonlocal changed
        snapshot = original_read(directory, filename)
        if filename == migration.NEW_CONFIG and not changed:
            changed = True
            if change == "new-primary":
                _write(
                    cni_dir / "05-new.conf",
                    {"name": "new", "cniVersion": "1.0.0", "type": "bridge"},
                )
            else:
                (cni_dir / PRIMARY).unlink()
        return snapshot

    monkeypatch.setattr(migration, "_read_file", read_then_change)
    assert not migration.migrate_cni_config(cni_dir)
    assert (cni_dir / migration.OLD_CONFIG).read_bytes() == old_bytes
    assert not (cni_dir / migration.BACKUP_DIRECTORY).exists()


def test_change_during_final_validation_cleans_empty_backup_but_not_old_file(
    cni_dir, monkeypatch
):
    original_check = migration._unchanged
    checks = 0
    old_bytes = (cni_dir / migration.OLD_CONFIG).read_bytes()

    def change_before_final_check(directory, state):
        nonlocal checks
        checks += 1
        if checks == 2:
            path = cni_dir / migration.NEW_CONFIG
            path.write_bytes(path.read_bytes() + b"\n")
        original_check(directory, state)

    monkeypatch.setattr(migration, "_unchanged", change_before_final_check)
    assert not migration.migrate_cni_config(cni_dir)
    assert checks == 2
    assert (cni_dir / migration.OLD_CONFIG).read_bytes() == old_bytes
    assert list((cni_dir / migration.BACKUP_DIRECTORY).iterdir()) == []


def test_readiness_observes_primary_race_and_never_writes(cni_dir, monkeypatch):
    primary = _read(cni_dir / PRIMARY)
    primary["cniVersion"] = "0.4.0"
    _write(cni_dir / PRIMARY, primary)
    old = _read(cni_dir / migration.OLD_CONFIG)
    old["delegates"] = [primary]
    _write(cni_dir / migration.OLD_CONFIG, old)
    original_read = migration._read_file
    changed = False

    def read_then_change(directory, filename):
        nonlocal changed
        snapshot = original_read(directory, filename)
        if filename == PRIMARY and not changed:
            changed = True
            _write(
                cni_dir / PRIMARY,
                {"name": "new", "cniVersion": "1.0.0", "type": "bridge"},
            )
        return snapshot

    monkeypatch.setattr(migration, "_read_file", read_then_change)
    old_bytes = (cni_dir / migration.OLD_CONFIG).read_bytes()
    assert not migration.migration_ready(cni_dir)
    assert (cni_dir / migration.OLD_CONFIG).read_bytes() == old_bytes
    assert not (cni_dir / migration.BACKUP_DIRECTORY).exists()


@pytest.mark.parametrize(
    "state, expected",
    [
        ("pending", 1),
        ("unsafe", 1),
        ("legacy", 0),
        ("absent", 0),
        ("absent-unsafe", 1),
        ("empty", 1),
    ],
)
def test_real_cli_check_exit_status_is_read_only(cni_dir, state, expected):
    if state == "unsafe":
        (cni_dir / migration.NEW_CONFIG).write_bytes(b"{")
    elif state == "legacy":
        primary = _read(cni_dir / PRIMARY)
        primary["cniVersion"] = "0.3.1"
        _write(cni_dir / PRIMARY, primary)
        old = _read(cni_dir / migration.OLD_CONFIG)
        old["delegates"] = [primary]
        _write(cni_dir / migration.OLD_CONFIG, old)
    elif state == "absent":
        (cni_dir / migration.OLD_CONFIG).unlink()
    elif state == "absent-unsafe":
        (cni_dir / migration.OLD_CONFIG).unlink()
        (cni_dir / migration.NEW_CONFIG).write_bytes(b"{")
    elif state == "empty":
        for path in cni_dir.iterdir():
            path.unlink()
    before = _bytes(cni_dir)
    result = subprocess.run(
        [
            sys.executable,
            str(Path(migration.__file__).resolve()),
            "--check",
            "--directory",
            str(cni_dir),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == expected, result.stderr
    if expected:
        assert "CNI migration is not ready:" in result.stderr
    else:
        assert not result.stderr
    assert _bytes(cni_dir) == before
    assert not (cni_dir / migration.BACKUP_DIRECTORY).exists()


def test_default_loop_polls_migration_without_running_readiness(cni_dir, monkeypatch):
    sleeps = []

    def stop_after_poll(seconds):
        sleeps.append(seconds)
        raise KeyboardInterrupt

    monkeypatch.setattr(migration.time, "sleep", stop_after_poll)
    with pytest.raises(KeyboardInterrupt):
        migration.main(["--directory", str(cni_dir)])
    assert sleeps == [migration.POLL_SECONDS]
    assert migration.POLL_SECONDS >= 2
    assert not (cni_dir / migration.OLD_CONFIG).exists()
    assert migration.migration_ready(cni_dir)


@pytest.mark.parametrize("name", [PRIMARY, migration.OLD_CONFIG, migration.NEW_CONFIG])
@pytest.mark.parametrize("network_name", [None, False, 1, [], {}, "", "  "])
def test_network_name_requires_a_nonempty_string(cni_dir, name, network_name):
    config = _read(cni_dir / name)
    config["name"] = network_name
    _write(cni_dir / name, config)
    _assert_refused(cni_dir)


@pytest.mark.parametrize("plugins", [None, {}, [], [False], [{}], [{"type": True}]])
def test_primary_conflist_requires_typed_plugin_objects(cni_dir, plugins):
    primary = _read(cni_dir / PRIMARY)
    primary["plugins"] = plugins
    _write(cni_dir / PRIMARY, primary)
    replacement = _read(cni_dir / migration.NEW_CONFIG)
    replacement["plugins"][0]["delegates"] = [primary]
    _write(cni_dir / migration.NEW_CONFIG, replacement)
    _assert_refused(cni_dir)


def test_rewrite_while_file_is_open_is_refused(cni_dir, monkeypatch):
    original_fstat = migration.os.fstat
    old = cni_dir / migration.OLD_CONFIG
    original_old = old.read_bytes()
    calls = 0

    def change_between_file_stats(fd):
        nonlocal calls
        info = original_fstat(fd)
        if info.st_ino == old.stat().st_ino:
            calls += 1
            if calls == 1:
                old.write_bytes(original_old + b"\n")
        return info

    monkeypatch.setattr(migration.os, "fstat", change_between_file_stats)
    assert not migration.migrate_cni_config(cni_dir)
    assert old.read_bytes() == original_old + b"\n"
    assert not (cni_dir / migration.BACKUP_DIRECTORY).exists()


def test_replaced_path_while_original_file_is_open_is_refused(cni_dir, monkeypatch):
    original_fstat = migration.os.fstat
    old = cni_dir / migration.OLD_CONFIG
    original_old = old.read_bytes()
    inode = old.stat().st_ino
    replaced = False

    def replace_after_read(fd):
        nonlocal replaced
        info = original_fstat(fd)
        if info.st_ino == inode and not replaced:
            replaced = True
            replacement = cni_dir / "replacement.tmp"
            replacement.write_bytes(original_old)
            replacement.replace(old)
        return info

    monkeypatch.setattr(migration.os, "fstat", replace_after_read)
    assert not migration.migrate_cni_config(cni_dir)
    assert replaced
    assert old.read_bytes() == original_old
    assert old.stat().st_ino != inode
    assert not (cni_dir / migration.BACKUP_DIRECTORY).exists()


def test_failed_atomic_move_preserves_source_and_existing_backups(cni_dir, monkeypatch):
    previous = cni_dir / migration.BACKUP_DIRECTORY / "previous"
    previous.mkdir(parents=True)
    backup = previous / migration.OLD_CONFIG
    backup.write_bytes(b"previous backup\n")
    before = _bytes(cni_dir)

    def deny_rename(*args, **kwargs):
        raise PermissionError("simulated node permission failure")

    monkeypatch.setattr(migration.os, "rename", deny_rename)
    assert not migration.migrate_cni_config(cni_dir)
    assert _bytes(cni_dir) == before
    assert list(previous.parent.iterdir()) == [previous]
    assert not migration.migration_ready(cni_dir)


@pytest.mark.parametrize("replacement", ["stale", "missing", "malformed", "symlink"])
def test_absent_old_with_unsafe_replacement_is_unready(cni_dir, replacement):
    (cni_dir / migration.OLD_CONFIG).unlink()
    path = cni_dir / migration.NEW_CONFIG
    if replacement == "stale":
        config = _read(path)
        config["plugins"][0]["delegates"][0]["name"] = "stale"
        _write(path, config)
    elif replacement == "missing":
        path.unlink()
    elif replacement == "malformed":
        path.write_bytes(b"{")
    else:
        target = cni_dir / "saved.tmp"
        path.replace(target)
        path.symlink_to(target)
    before = _bytes(cni_dir)
    assert not migration.migration_ready(cni_dir)
    assert not migration.migrate_cni_config(cni_dir)
    assert _bytes(cni_dir) == before
    assert not (cni_dir / migration.BACKUP_DIRECTORY).exists()


def test_absent_old_with_verified_modern_replacement_is_ready(cni_dir):
    (cni_dir / migration.OLD_CONFIG).unlink()
    before = _bytes(cni_dir)
    assert migration.migration_ready(cni_dir)
    assert not migration.migrate_cni_config(cni_dir)
    assert _bytes(cni_dir) == before


def test_legacy_stale_old_config_is_preserved_but_not_ready(cni_dir):
    primary = _read(cni_dir / PRIMARY)
    primary["cniVersion"] = "0.4.0"
    _write(cni_dir / PRIMARY, primary)
    _assert_refused(cni_dir)
    old = _read(cni_dir / migration.OLD_CONFIG)
    old["delegates"] = [primary]
    _write(cni_dir / migration.OLD_CONFIG, old)
    before = _bytes(cni_dir)
    assert migration.migration_ready(cni_dir)
    assert not migration.migrate_cni_config(cni_dir)
    assert _bytes(cni_dir) == before


def test_legacy_primary_without_old_config_is_unready(cni_dir):
    primary = _read(cni_dir / PRIMARY)
    primary["cniVersion"] = "0.4.0"
    _write(cni_dir / PRIMARY, primary)
    (cni_dir / migration.OLD_CONFIG).unlink()
    before = _bytes(cni_dir)
    assert not migration.migration_ready(cni_dir)
    assert not migration.migrate_cni_config(cni_dir)
    assert _bytes(cni_dir) == before


@pytest.mark.parametrize(
    "replacement",
    ["foreign-bytes", "identical-bytes-new-inode", "same-inode-new-bytes"],
)
def test_source_replaced_at_rename_is_restored_exclusively(
    cni_dir, monkeypatch, replacement
):
    original_rename = migration.os.rename
    old = cni_dir / migration.OLD_CONFIG
    producer_bytes = old.read_bytes()
    if replacement in ("foreign-bytes", "same-inode-new-bytes"):
        producer_bytes = b'{"name":"producer","cniVersion":"1.0.0","type":"bridge"}\n'
    producer_inode = None

    def replace_then_rename(*args, **kwargs):
        nonlocal producer_inode
        if replacement == "same-inode-new-bytes":
            old.write_bytes(producer_bytes)
        else:
            producer = cni_dir / "producer.tmp"
            producer.write_bytes(producer_bytes)
            producer.replace(old)
        producer_inode = old.stat().st_ino
        original_rename(*args, **kwargs)

    monkeypatch.setattr(migration.os, "rename", replace_then_rename)
    preserved_primary = (cni_dir / PRIMARY).read_bytes()
    preserved_new = (cni_dir / migration.NEW_CONFIG).read_bytes()
    assert not migration.migrate_cni_config(cni_dir)
    backups = list((cni_dir / migration.BACKUP_DIRECTORY).rglob(migration.OLD_CONFIG))
    assert len(backups) == 1
    assert old.read_bytes() == producer_bytes
    assert backups[0].read_bytes() == producer_bytes
    assert old.stat().st_ino == backups[0].stat().st_ino == producer_inode
    assert _consumer(cni_dir)[0] == migration.OLD_CONFIG
    assert (cni_dir / PRIMARY).read_bytes() == preserved_primary
    assert (cni_dir / migration.NEW_CONFIG).read_bytes() == preserved_new
    assert not migration.migration_ready(cni_dir)


@pytest.mark.parametrize("name", [PRIMARY, migration.NEW_CONFIG])
def test_primary_or_replacement_changed_at_rename_restores_old_bytes(
    cni_dir, monkeypatch, name
):
    original_rename = migration.os.rename
    old_bytes = (cni_dir / migration.OLD_CONFIG).read_bytes()
    changed_bytes = None

    def change_then_rename(*args, **kwargs):
        nonlocal changed_bytes
        path = cni_dir / name
        config = _read(path)
        config["name"] = "producer-change"
        producer = cni_dir / "producer.tmp"
        _write(producer, config)
        producer.replace(path)
        changed_bytes = path.read_bytes()
        original_rename(*args, **kwargs)

    monkeypatch.setattr(migration.os, "rename", change_then_rename)
    assert not migration.migrate_cni_config(cni_dir)
    old = cni_dir / migration.OLD_CONFIG
    backups = list((cni_dir / migration.BACKUP_DIRECTORY).rglob(migration.OLD_CONFIG))
    assert len(backups) == 1
    assert old.read_bytes() == backups[0].read_bytes() == old_bytes
    assert old.stat().st_ino == backups[0].stat().st_ino
    assert (cni_dir / name).read_bytes() == changed_bytes
    assert _consumer(cni_dir)[0] == migration.OLD_CONFIG
    assert not migration.migration_ready(cni_dir)


def test_restoration_never_overwrites_new_source_installed_after_rename(
    cni_dir, monkeypatch
):
    original_rename = migration.os.rename
    old = cni_dir / migration.OLD_CONFIG
    original_old = old.read_bytes()
    producer_bytes = b'{"name":"new-source","cniVersion":"1.0.0","type":"bridge"}\n'
    producer_inode = None

    def rename_then_install(*args, **kwargs):
        nonlocal producer_inode
        original_rename(*args, **kwargs)
        old.write_bytes(producer_bytes)
        producer_inode = old.stat().st_ino

    monkeypatch.setattr(migration.os, "rename", rename_then_install)
    assert not migration.migrate_cni_config(cni_dir)
    backups = list((cni_dir / migration.BACKUP_DIRECTORY).rglob(migration.OLD_CONFIG))
    assert len(backups) == 1
    assert backups[0].read_bytes() == original_old
    assert old.read_bytes() == producer_bytes
    assert old.stat().st_ino == producer_inode
    assert _consumer(cni_dir)[0] == migration.OLD_CONFIG
    assert not migration.migration_ready(cni_dir)


def test_failed_restore_keeps_backup_and_readiness_recovers_without_latches(
    cni_dir, monkeypatch
):
    original_rename = migration.os.rename
    old_bytes = (cni_dir / migration.OLD_CONFIG).read_bytes()

    def change_primary_then_rename(*args, **kwargs):
        primary = _read(cni_dir / PRIMARY)
        primary["name"] = "new-primary"
        _write(cni_dir / PRIMARY, primary)
        original_rename(*args, **kwargs)

    def deny_link(*args, **kwargs):
        raise PermissionError("simulated exclusive restoration failure")

    monkeypatch.setattr(migration.os, "rename", change_primary_then_rename)
    monkeypatch.setattr(migration.os, "link", deny_link)
    assert not migration.migrate_cni_config(cni_dir)
    assert not (cni_dir / migration.OLD_CONFIG).exists()
    backups = list((cni_dir / migration.BACKUP_DIRECTORY).rglob(migration.OLD_CONFIG))
    assert len(backups) == 1
    assert backups[0].read_bytes() == old_bytes
    before = _bytes(cni_dir)
    assert not migration.migration_ready(cni_dir)
    assert _bytes(cni_dir) == before

    # The native producer converges: no state file or manual reset is necessary.
    replacement = _read(cni_dir / migration.NEW_CONFIG)
    replacement["plugins"][0]["delegates"] = [_read(cni_dir / PRIMARY)]
    _write(cni_dir / migration.NEW_CONFIG, replacement)
    converged = _bytes(cni_dir)
    assert migration.migration_ready(cni_dir)
    assert not migration.migrate_cni_config(cni_dir)
    assert _bytes(cni_dir) == converged
    assert backups[0].read_bytes() == old_bytes


def test_backup_change_during_post_rename_validation_is_observed(cni_dir, monkeypatch):
    original_read = migration._read_file
    original_rename = migration.os.rename
    old_bytes = (cni_dir / migration.OLD_CONFIG).read_bytes()
    moved = False
    changed = False

    def mark_rename(*args, **kwargs):
        nonlocal moved
        original_rename(*args, **kwargs)
        moved = True

    def change_backup_while_reading_replacement(directory, filename):
        nonlocal changed
        snapshot = original_read(directory, filename)
        if moved and filename == migration.NEW_CONFIG and not changed:
            changed = True
            backup = next(
                (cni_dir / migration.BACKUP_DIRECTORY).rglob(migration.OLD_CONFIG)
            )
            backup.write_bytes(old_bytes + b"\n")
        return snapshot

    monkeypatch.setattr(migration.os, "rename", mark_rename)
    monkeypatch.setattr(
        migration, "_read_file", change_backup_while_reading_replacement
    )
    assert not migration.migrate_cni_config(cni_dir)
    assert changed
    old = cni_dir / migration.OLD_CONFIG
    backup = next((cni_dir / migration.BACKUP_DIRECTORY).rglob(migration.OLD_CONFIG))
    assert old.read_bytes() == backup.read_bytes() == old_bytes + b"\n"
    assert old.stat().st_ino == backup.stat().st_ino
    assert _consumer(cni_dir)[0] == migration.OLD_CONFIG


@pytest.mark.parametrize("state", ["forward", "legacy", "migrated"])
def test_earlier_multus_config_cannot_shadow_the_verified_config(cni_dir, state):
    if state == "legacy":
        primary = _read(cni_dir / PRIMARY)
        primary["cniVersion"] = "0.3.1"
        _write(cni_dir / PRIMARY, primary)
        old = _read(cni_dir / migration.OLD_CONFIG)
        old["delegates"] = [primary]
        _write(cni_dir / migration.OLD_CONFIG, old)
    elif state == "migrated":
        (cni_dir / migration.OLD_CONFIG).unlink()
    _write(cni_dir / "00-a.conflist", _read(cni_dir / migration.NEW_CONFIG))
    before = _bytes(cni_dir)
    assert not migration.migrate_cni_config(cni_dir)
    assert not migration.migration_ready(cni_dir)
    assert _consumer(cni_dir)[0] == "00-a.conflist"
    assert _bytes(cni_dir) == before


def test_loop_reports_refusal_and_exits_promptly_on_sigterm(cni_dir):
    (cni_dir / migration.NEW_CONFIG).write_bytes(b"{")
    before = _bytes(cni_dir)
    command = [
        sys.executable,
        str(Path(migration.__file__).resolve()),
        "--directory",
        str(cni_dir),
    ]
    with subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    ) as process:
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    pytest.fail("migration loop exited before receiving SIGTERM")
                if select.select([process.stderr], [], [], 0.05)[0]:
                    message = process.stderr.readline()
                    break
            else:
                pytest.fail("unsafe migration produced no diagnostic")
            assert "CNI migration is not ready:" in message
            process.terminate()
            _, remaining = process.communicate(timeout=2)
            assert process.returncode == 0, remaining
            assert _bytes(cni_dir) == before
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)


@pytest.mark.parametrize("kind", ["conf", "conflist"])
@pytest.mark.parametrize("version", ["0.4.0", "1.0.0"])
def test_numeric_reserialization_of_primary_remains_usable(cni_dir, kind, version):
    primary = _read(cni_dir / PRIMARY)
    if kind == "conf":
        primary = {"name": primary["name"], "type": "calico"}
        (cni_dir / PRIMARY).unlink()
    name = "10-calico." + kind
    primary["cniVersion"] = version
    primary["custom"] = {"number": 1.0}
    _write(cni_dir / name, primary)
    delegate = copy.deepcopy(primary)
    delegate["custom"]["number"] = 1
    target = migration.OLD_CONFIG if version == "0.4.0" else migration.NEW_CONFIG
    config = _read(cni_dir / target)
    if target == migration.OLD_CONFIG:
        config["delegates"] = [delegate]
    else:
        config["plugins"][0]["delegates"] = [delegate]
    _write(cni_dir / target, config)
    before = _bytes(cni_dir)
    assert migration.migrate_cni_config(cni_dir) == (version == "1.0.0")
    assert migration.migration_ready(cni_dir)
    assert (cni_dir / name).read_bytes() == before[name]
    assert (cni_dir / target).read_bytes() == before[target]
    if version == "0.4.0":
        assert _bytes(cni_dir) == before
