"""Common backup/restore cases and extra checks for Loader-only isolation."""


import asyncio
import zipfile
from datetime import date
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

PROBE = "tests/contracts/storage/backup_files_contract.py"
PROBES = (
    ("utils.backup.backup_core", PROBE,
     "write_backup_zip copy_and_rebase_paths backup_and_package backup_task_lock"),
    ("utils.backup.restore", PROBE,
     "RestoreEntry RestorePreview RestoreResult RestoreError preview_entries preview_restore apply_restore"),
)


async def tree_cases(root, loader):
    from gsuid_core.utils.backup import hints
    from gsuid_core.utils.plugins_config.gs_config import backup_config
    from gsuid_core.webconsole import backup_api as api

    folder = root / "selector"
    folder.mkdir()
    nested = folder / "nested"
    nested.mkdir()
    (nested / "a").write_bytes(b"123")
    (nested / "b").touch()
    (folder / ".hidden").write_bytes(b"hidden")
    for name, size in (("data", 1), ("cfg", 2), ("big", 9), ("other", 9)):
        (folder / name).write_bytes(b"x" * size)
    for name, kind in (("data", "user_data"), ("cfg", "config"), ("big", "regenerable"),
                       ("nested/a", "config"), ("missing", "user_data")):
        hints.register_backup_path("Example", folder / name, kind, name)
    path = "Example/selector"
    backup_config.set_config("backup_dir", [path + "/nested"])
    backup_config.set_config("backup_hint_applied", [hint.rel for hint in hints.get_backup_hints()])
    pages = [api.list_backup_dir(path, sort, offset, limit) for sort, offset, limit in (
        ("size", -1, 2), ("count", 0, 0), ("hint", 0, 201), ("other", 7, 5),
    )]
    assert pages[0]["omitted_count"] == 3 and pages[0]["size_bytes"] == 24
    assert pages[1]["children"][0]["file_count"] == 2
    assert [item["name"] for item in pages[2]["children"]] == ["data", "cfg", "nested", "other", "big"]
    assert pages[3]["children"] == [] and pages[3]["sort"] == "size"
    pages.append(api.list_backup_dir(".", root=nested))
    pages.append(await api.get_backup_file_tree("Example\\selector", "hint", 1, 2))
    pages.append(await api.get_backup_file_tree(path + "/missing"))
    result = await api.get_backup_hint_entries()
    entries = [e for e in result["data"] if e["path"].startswith(path + "/")]
    assert len(entries) == 5 and [e["desc"] for e in entries if e["selected"]] == ["nested/a"]
    if loader:
        assert result["data"] == entries
        (nested / "private.db").write_bytes(b"private")
        (folder / "disguised").write_bytes(b"SQLite format 3\x00")
        hints.register_backup_path("Example", nested / "private.db", "user_data", "excluded")
        hints.register_backup_path("Example", root.parent / "outside", "config", "excluded")
        from gsuid_core.utils.backup.dir_stats import clear_dir_stats_cache

        clear_dir_stats_cache()
        assert api.list_backup_dir(path, "hint", 0, 201) == pages[2]
        assert (await api.get_backup_hint_entries())["data"] == entries
        assert api.list_backup_dir("") == api.list_backup_dir("Example")
        assert not hasattr(api, "delete_backup") and not hasattr(api, "upload_init")
    hints.unregister_backup_paths("Example")
    return pages, entries


def make_zip(path, files):
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in files:
            zf.writestr(name, data)
    return path


def summarize(preview):
    assert preview.pop("free_bytes") > 0
    if preview["manifest"]:
        assert preview["manifest"].pop("created_at")
    return preview


async def common_cases(root):
    from gsuid_core.data_store import backup_path
    from gsuid_core.utils.backup import backup_core as core
    from gsuid_core.utils.backup import hints, restore
    from gsuid_core.utils.backup.zip_manifest import BACKUP_MANIFEST_NAME
    from gsuid_core.utils.plugins_config.gs_config import backup_config

    folder = root / "docs"
    folder.mkdir()
    (folder / "nested").mkdir()
    first, second = folder / "a.txt", folder / "nested" / "中文.txt"
    first.write_bytes(b"zip")
    second.write_bytes(b"next")
    hints.register_backup_path("Example", folder, "user_data", "fixture")
    day = date.today().isoformat()
    zip_path = backup_path / f"sample-{day}.zip"
    assert core.copy_and_rebase_paths([first, folder, folder, second], " sample ") == 0
    assert core.write_backup_zip([first], "single", day) == 0
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        last = zf.infolist()[-1]
        assert last.filename == BACKUP_MANIFEST_NAME and last.compress_type == zipfile.ZIP_STORED
        assert zf.read("Example/docs/a.txt") == b"zip"
    with zipfile.ZipFile(backup_path / f"single-{day}.zip") as zf:
        assert zf.namelist() == ["Example/docs/a.txt", BACKUP_MANIFEST_NAME]
    # Mark the default hints handled for this isolated profile. The explicit
    # directory is the only one eligible for automatic packaging.
    backup_config.set_config("backup_dir", ["Example/docs"])
    backup_config.set_config("backup_hint_applied", [hint.rel for hint in hints.get_backup_hints()])
    assert await core.backup_and_package("async") == 0
    with zipfile.ZipFile(backup_path / f"async-{day}.zip") as zf:
        assert zf.namelist() == names
    first.write_bytes(b"old")
    second.unlink()
    preview = summarize(restore.preview_restore(zip_path))
    assert preview["manifest"]["roots"] == ["Example/docs"]
    assert preview["manifest"]["file_count"] == 2 and preview["manifest"]["total_bytes"] == 7
    assert preview["conflict_same_size"] == preview["new_files"] == 1
    assert preview["digest"] == sha256(b"Example/docs/a.txt").hexdigest()
    assert preview["can_restore"] and not preview["pending_db"]
    errors = []
    with core.backup_task_lock:
        assert core.copy_and_rebase_paths([first], "occupied") == -7
        try:
            restore.apply_restore(zip_path, "skip", "")
        except restore.RestoreError as exc:
            errors.append(str(exc))
    skipped = restore.apply_restore(zip_path, "skip", "")
    assert skipped["written"] == skipped["skipped"] == 1 and first.read_bytes() == b"old"
    assert second.read_bytes() == b"next"
    for mode in ("wrong", "overwrite"):
        try:
            restore.apply_restore(zip_path, mode, preview["digest"])
        except restore.RestoreError as exc:
            errors.append(str(exc))
    assert len(errors) == 3
    changed = summarize(restore.preview_restore(zip_path))
    assert changed["conflict_count"] == 2 and changed["digest"] != preview["digest"]
    applied = restore.apply_restore(zip_path, "overwrite", changed["digest"])
    assert first.read_bytes() == b"zip" and applied["overwritten"] == 2
    saved = applied.pop("pre_restore_file")
    assert saved.startswith("pre-restore-") and saved.endswith(f"-{day}.zip")
    with zipfile.ZipFile(backup_path / saved) as zf:
        assert zf.read("Example/docs/a.txt") == b"old"
        assert zf.read("Example/docs/nested/中文.txt") == b"next"
    legacy = make_zip(backup_path / "legacy.zip", [("Example/a.txt", b"new")])
    warning = summarize(restore.preview_restore(legacy))
    assert warning["warnings"] and warning["can_restore"] and warning["manifest"] is None

    def entry(name, **changes):
        return dict(restore.RestoreEntry(path=name, size=3, is_dir=False, is_symlink=False, encrypted=False),
                    **changes)

    classified = summarize(restore.preview_entries([
        entry("Example/a"), entry("Example/A"), entry("Example/a/x"),
        entry("Example/docs/a.txt/x"), entry("Example/docs"), entry("Example/../x"),
        entry("Example/linked", is_symlink=True), entry("Example/secret", encrypted=True),
    ], None, []))
    assert not classified["can_restore"]
    assert classified["rejected_count"] == 4 and classified["type_conflict_count"] == 3
    capped = restore.preview_entries([entry(f"../fixture{i}") for i in range(202)], None, [])
    assert capped["rejected_count"] == 202 and len(capped["rejected"]) == 200
    return dict(names=names, preview=preview, changed=changed, skipped=skipped, applied=applied,
                classified=classified, warning=warning, errors=errors)


def denied(call):
    from port_errors import Unsupported

    try:
        call()
    except Unsupported:
        return
    raise AssertionError("resource archive operation escaped the management boundary")


def assert_invalid(path):
    from gsuid_core.utils.backup import restore

    preview = restore.preview_restore(path)
    assert preview["rejected_count"] and not preview["can_restore"]
    try:
        restore.apply_restore(path, "skip", "")
    except restore.RestoreError:
        return
    raise AssertionError("forbidden entry was ignored")


async def loader_cases(root):
    from gsuid_core.data_store import backup_path
    from gsuid_core.utils.backup import backup_core as core
    from gsuid_core.utils.backup import restore
    from gsuid_core.utils.backup.backup_files import backup_file
    from gsuid_core.utils.backup.zip_manifest import BACKUP_MANIFEST_NAME
    from gsuid_core.utils.database import base_models
    from gsuid_core.utils.plugins_config.gs_config import backup_config
    from plugin_backup_archive import staged_file
    from plugin_bindings import binding_scope
    from port_errors import Unsupported
    from service_settings import management_scope

    files = root / "docs"
    archive = backup_path / "legacy.zip"
    held = backup_path / "held"
    try:
        with staged_file(archive, ".test") as handle:
            temporary = Path(handle.name)
            handle.close()
            temporary.rename(held)
            temporary.write_bytes(b"changed")
    except Unsupported:
        assert temporary.read_bytes() == b"changed" and zipfile.is_zipfile(archive)
        temporary.unlink()
        held.unlink()
    else:
        raise AssertionError("foreign staging file was published")
    snapshots = root / "cancelled"
    snapshots.mkdir()
    copying = asyncio.create_task(backup_file(files / "a.txt", snapshots))
    await asyncio.sleep(0)
    copying.cancel()
    try:
        await copying
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("dated copy ignored cancellation")
    assert not list(snapshots.iterdir())
    denied(lambda: core.copy_and_rebase_paths([files]))
    denied(lambda: restore.preview_restore(archive))
    with management_scope():
        denied(lambda: restore.apply_restore(archive, "skip", ""))
    with management_scope(writable=True):
        with binding_scope("actor", "adapter", True, writable=True):
            denied(lambda: core.copy_and_rebase_paths([files]))
        await asyncio.to_thread(denied, lambda: restore.apply_restore(archive, "skip", ""))
        for foreign in (root.parent, root.parent / "GsData.db", root.parent / "configs",
                        backup_path, files / ".." / "docs", root / "fake.sqlite3", root / "fake.db-wal"):
            denied(lambda: core.copy_and_rebase_paths([files, foreign], "bad"))
        denied(lambda: core.write_backup_zip([files], "../unsafe", "today"))
        denied(lambda: restore.preview_restore(files / "payload.zip"))
        active = root / "logical.data"
        with patch.object(base_models, "is_live_sqlite", lambda path: path == active):
            denied(lambda: core.copy_and_rebase_paths([active], "bad"))
            assert_invalid(make_zip(backup_path / "registered.zip", [("Example/logical.data", b"x")]))
        assert not active.exists()
        backup_config.set_config("backup_dir", ["Example/docs", "GsData.db"])
        denied(lambda: core.copy_and_rebase_paths(file_id="bad"))
        assert not list(backup_path.glob("bad*"))
        backup_config.set_config("backup_dir", ["Example/docs"])
        for foreign in ("../outside", "another/file", "GsData.db", "configs/a", "plugins_configs/b",
                        "Example/file.db", "Example/file.sqlite-shm", "Example/file:stream",
                        "Example/a.restore-pending", backup_path.name + "/archive.zip"):
            problem = make_zip(backup_path / "bad.zip", [("Example/sentinel", b"first"), (foreign, b"x")])
            assert_invalid(problem)
        assert not (root / "sentinel").exists()
        invalid = make_zip(backup_path / "hidden.zip", [
            ("Example/sentinel", b"first"), ("Example/payload.bin", b"SQLite format 3\x00"),
        ])
        try:
            restore.apply_restore(invalid, "skip", "")
        except restore.RestoreError:
            pass
        else:
            raise AssertionError("SQLite payload was extracted")
        assert not (root / "sentinel").exists()
        invalid = make_zip(backup_path / "crc.zip", [
            ("Example/sentinel", b"first"), ("Example/broken", b"change_this"),
        ])
        invalid.write_bytes(invalid.read_bytes().replace(b"change_this", b"damaged_crc"))
        try:
            restore.apply_restore(invalid, "skip", "")
        except zipfile.BadZipFile:
            pass
        else:
            raise AssertionError("corrupt archive was extracted")
        assert not (root / "sentinel").exists()
        invalid = make_zip(backup_path / "rollback.zip", [
            ("Example/sentinel", b"first"), ("Example/last", b"second"),
        ])
        replace = Path.replace

        def fail_last(self, target):
            if target == root / "last":
                raise OSError("fixture failure")
            return replace(self, target)

        with patch.object(Path, "replace", fail_last):
            try:
                restore.apply_restore(invalid, "skip", "")
            except OSError:
                pass
            else:
                raise AssertionError("write failure was hidden")
        assert not (root / "sentinel").exists()
        assert not (root / "last").exists()
        assert not core.backup_task_lock.locked()
        intact = backup_path / f"async-{date.today().isoformat()}.zip"
        original = intact.read_bytes()
        task = asyncio.create_task(core.backup_and_package("async"))
        await asyncio.sleep(0)
        assert core.backup_task_lock.locked()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("backup ignored cancellation")
        assert not core.backup_task_lock.locked() and not list(backup_path.glob("*.part"))
        assert intact.read_bytes() == original
        with zipfile.ZipFile(intact) as zf:
            assert zf.namelist()[-1] == BACKUP_MANIFEST_NAME
        interrupted = asyncio.create_task(core.backup_and_package("expired"))
        await asyncio.sleep(0)
        assert core.backup_task_lock.locked()
    try:
        await interrupted
    except Unsupported:
        pass
    else:
        raise AssertionError("archive worker retained an expired management grant")
    assert not list(backup_path.glob("expired*")) and not list(backup_path.glob("*.part"))


async def retire_while_packing(runtime):
    from gsuid_core.data_store import backup_path
    from gsuid_core.utils.backup import backup_core as core
    from port_errors import Unsupported
    from service_settings import management_scope

    with management_scope(writable=True):
        task = asyncio.create_task(core.backup_and_package("aborted"))
        await asyncio.sleep(0)
        assert core.backup_task_lock.locked()
        await runtime.stop()
        try:
            await task
        except Unsupported:
            pass
        else:
            raise AssertionError("retired generation published a backup")
    assert not core.backup_task_lock.locked()
    assert not list(backup_path.glob("aborted*")) and not list(backup_path.glob("*.part"))
