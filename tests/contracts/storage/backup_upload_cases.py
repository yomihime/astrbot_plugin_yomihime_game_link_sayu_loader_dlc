"""Chunking and retention cases for the offline two-sided backup probe."""

import asyncio
from datetime import date, timedelta
import os
from pathlib import Path
import re
import shutil
import time
from types import SimpleNamespace
from unittest.mock import patch

from contracts.storage.backup_archive_cases import denied


async def pieces(*chunks):
    for chunk in chunks:
        yield chunk


async def uploads():
    from gsuid_core.data_store import backup_path
    from gsuid_core.utils.backup import restore

    init, session = restore.init_upload, restore.upload_session
    append, complete = restore.append_upload_chunk, restore.complete_upload
    result = [init(name, size) for name, size in (
        ("../name.zip", 1), ("test.txt", 1), ("a:stream.zip", 1), ("a.zip", 0), ("a.zip", -1)
    )]
    with patch.object(shutil, "disk_usage", return_value=SimpleNamespace(free=1)):
        result.append(init("abc.zip", 2))
    assert all(not uid and not size and error for uid, size, error in result)
    assert session("invalid") is None and session("a" * 32) is None
    result.extend((await append("invalid", 0, pieces(b"x")), complete("invalid")))

    def start(size):
        uid, chunk, error = init("示例.ZIP", size)
        assert re.fullmatch("[a-f0-9]{32}", uid) and chunk == 8 * 1024**2 and not error
        path = backup_path / ".uploads" / f"{uid}.part"
        assert session(uid) == dict(name="示例.ZIP", declared=size, received=0, path=path)
        return uid, path

    stale, remainder = start(5)
    old = time.time() - 2 * 86400
    os.utime(remainder, (old, old))
    bad, invalid = start(3)
    assert session(stale) is None and not remainder.exists()

    async def interrupted():
        yield b"x"
        raise OSError("fixture")

    try:
        await append(bad, 0, interrupted())
    except OSError as exc:
        result.append(type(exc).__name__)
    else:
        raise AssertionError("interrupted stream reported success")
    assert session(bad)["received"] == 0 and invalid.read_bytes() == b""
    result.append(await append(bad, 0, pieces(b"x" * (restore.UPLOAD_CHUNK_SIZE + 1))))
    result.append(await append(bad, 0, pieces(b"long")))
    assert invalid.read_bytes() == b""
    assert await append(bad, 0, pieces(b"bad")) == (3, "")
    result.append(complete(bad))
    assert session(bad) is None and not invalid.exists()
    bad, invalid = start(16)
    assert await append(bad, 0, pieces(b"SQLite format 3\x00")) == (16, "")
    result.append(complete(bad))
    assert session(bad) is None and not invalid.exists()
    partial, remainder = start(2)
    assert await append(partial, 0, pieces(b"1")) == (1, "")
    result.append(complete(partial))
    assert session(partial) is None and remainder.read_bytes() == b"1"

    data = (backup_path / "legacy.zip").read_bytes()
    for suffix in ("", "-2"):
        uid, part = start(len(data))
        with restore._upload_append_lock:
            result.extend((await append(uid, 0, pieces(b"1")), complete(uid)))
        result.append(await append(uid, 2, pieces(b"gap")))
        assert await append(uid, 0, pieces(data[:2], b"", data[2:5])) == (5, "")
        assert await append(uid, 0, pieces(b"retry")) == (5, "")
        assert session(uid)["received"] == 5 and part.read_bytes() == data[:5]
        assert await append(uid, 5, pieces(data[5:])) == (len(data), "")
        name, error = complete(uid)
        assert name == f"upload-示例-{date.today()}{suffix}.zip" and not error
        assert session(uid) is None and not part.exists() and (backup_path / name).read_bytes() == data
        assert restore.preview_restore(backup_path / name)["can_restore"]
        result.extend((name, complete(uid)))

    uid, part = start(len(data))
    await append(uid, 0, pieces(data))
    with patch.object(os, "replace", side_effect=OSError("fixture")):
        try:
            complete(uid)
        except OSError as exc:
            result.append(type(exc).__name__)
        else:
            raise AssertionError("failed publication reported success")
    assert not restore._upload_append_lock.locked() and session(uid) is None and part.read_bytes() == data
    return result


def retention():
    from gsuid_core.data_store import backup_path, error_mark_path
    from gsuid_core.utils.backup import backup_core as core, backup_files as files
    from gsuid_core.utils.plugins_config.gs_config import log_config

    def day(age):
        return (date.today() - timedelta(days=age)).isoformat()

    old, edge = day(31), day(30)
    archive = backup_path / f"old-{old}.zip"
    directory = backup_path / f"nested-{old}"
    directory.mkdir()
    (directory / "old").touch()
    retained = [backup_path / name for name in (f"edge-{edge}.zip", f".hidden-{old}", "x-2021-02-30.zip")]
    for path in (*retained, archive):
        path.touch()
    counts = [core.remove_old_backups(), core.remove_old_backups()]
    assert counts == [2, 0] and not archive.exists() and not directory.exists()
    assert all(path.exists() for path in retained) and (backup_path / ".uploads").is_dir()
    archive.touch()
    with patch.object(Path, "unlink", side_effect=PermissionError("fixture")):
        assert core.remove_old_backups() == 0 and archive.exists()
    assert core.remove_old_backups() == 1 and not archive.exists()

    logs = files.LOG_PATH
    old = time.time() - 10 * 86400
    expired = [logs / "fixture.log", error_mark_path / "error_report_fixture.json"]
    retained = [error_mark_path / "fixture.json", logs / "recent.log"]
    for path in (*expired, *retained):
        path.touch()
        if path != retained[-1]:
            os.utime(path, (old, old))
    for name in ("traces", "http_traces"):
        base = logs / name
        folder = base / day(9)
        folder.mkdir(parents=True)
        (folder / "01.jsonl").touch()
        (folder / "count").touch()
        legacy = base / f"{day(11)}.jsonl"
        legacy.touch()
        expired.extend((folder, legacy))
        edge = base / f"{day(8)}.jsonl"
        edge.touch()
        os.utime(edge, (old, old))
        retained.append(edge)
    for value in ("0", "-1", " 12 "):
        log_config.set_config("ScheduledCleanLogDay", value)
        assert files.clean_log() is None and all(path.exists() for path in expired)
    log_config.set_config("ScheduledCleanLogDay", "invalid")
    with patch.object(Path, "unlink", side_effect=PermissionError("fixture")):
        try:
            files.clean_log()
        except PermissionError:
            assert all(path.exists() for path in expired)
        else:
            raise AssertionError("daily log removal failure was hidden")
    assert files.clean_log() is None
    assert all(not path.exists() for path in expired) and all(path.exists() for path in retained)
    return dict(counts=counts, removed=len(expired), retained=len(retained))


async def denied_async(task):
    from port_errors import Unsupported

    try:
        await task
    except Unsupported:
        return
    raise AssertionError("upload bypassed management or generation checks")


async def guards():
    from gsuid_core.logger import _trace
    from gsuid_core.utils.backup import backup_core as core, backup_files as files, restore
    from gsuid_core.utils.zip_safe import MAX_UPLOAD_BYTES
    from plugin_bindings import binding_scope
    from service_settings import management_scope

    def start():
        return restore.init_upload("private.zip", 3)[0]

    for scope in (management_scope(), binding_scope("actor", "adapter", True, writable=True)):
        with scope:
            for call in (start, core.remove_old_backups, files.clean_log):
                denied(call)
    with management_scope(writable=True):
        await asyncio.to_thread(denied, start)
        with binding_scope("actor", "adapter", True, writable=True):
            denied(start)
            denied(files.clean_log)
        with core.backup_task_lock:
            denied(core.remove_old_backups)
        assert restore.init_upload("huge.zip", MAX_UPLOAD_BYTES + 1)[2]
        root = _trace.resources / "traces"
        root.mkdir(parents=True, exist_ok=True)
        expired = root / "2000-01-01.jsonl"
        expired.touch()
        files.clean_log()
        assert not expired.exists()
        uid = start()
        dto = restore.upload_session(uid)
        part = dto["path"]
        dto.update(path=part.parent / "other", received=3, declared=4)
        assert restore.upload_session(uid)["path"] == part
        append = restore.append_upload_chunk
        task = asyncio.create_task(append(uid, 0, pieces(b"abc")))
        await asyncio.sleep(0)
        assert restore.complete_upload(uid)[1] == "分块正在写入，请稍后重试"
        assert await append(uid, 0, pieces(b"abc")) == (0, "另一个分块正在写入")
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("cancelled append completed")
        assert not part.read_bytes() and not restore._upload_append_lock.locked()

        async def finalized():
            assert restore.complete_upload(uid) == ("", "文件未收完")
            yield b"abc"

        assert await append(uid, 0, finalized()) == (-1, "上传会话不存在")
        assert not part.read_bytes()
        uid = start()
        part = restore.upload_session(uid)["path"]

        async def changed():
            part.rename(part.with_suffix(".original"))
            part.touch()
            yield b"abc"

        await denied_async(append(uid, 0, changed()))
        assert not part.read_bytes()
        denied(lambda: restore.complete_upload(uid))
        uid = start()
        part = restore.upload_session(uid)["path"]
        pending = asyncio.create_task(append(uid, 0, pieces(b"abc")))
        await asyncio.sleep(0)
        assert restore._upload_append_lock.locked()
    await denied_async(pending)
    assert not part.read_bytes() and not restore._upload_append_lock.locked()
    denied(lambda: restore.upload_session(uid))
    denied(lambda: restore.complete_upload(uid))
    return uid
