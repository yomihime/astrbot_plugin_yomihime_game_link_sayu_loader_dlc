"""Compare private archive creation, restore, directory statistics and file helpers offline."""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.storage.backup_archive_cases import (
    assert_invalid,
    common_cases,
    loader_cases,
    make_zip,
    retire_while_packing,
    tree_cases,
)
from contracts.storage.backup_archive_cases import (
    denied as forbidden_archive,
)
from contracts.storage.backup_upload_cases import (
    denied_async,
    guards,
    pieces,
    retention,
    uploads,
)
from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.reference import COMMIT, REFERENCE, copy_reference  # noqa: E402


def cleanup(clear, root):
    root.mkdir(parents=True)
    (root / "nested.jpg").mkdir()
    for file in ("a.jpg", "b.png", "nested.jpg/c.jpg"):
        (root / file).write_text("fixture", "ascii")

    def inventory():
        return sorted(x.relative_to(root).as_posix() for x in root.rglob("*"))

    clear(root, "*.jpg")
    first = inventory()
    clear(root, "**/*.jpg")
    second = inventory()
    clear(root / "missing", "*.jpg")
    return [first, second]


def metadata():
    from gsuid_core.utils.backup import zip_manifest as manifest
    from gsuid_core.utils.backup.restore import validate_entry_name

    names = (
        "a/b.txt", "dir/sub/", "中文目录/文件.txt", "a\\b", "x" * 255,
        "", "/abs/x.txt", "C:/win/x.txt", "C:\\win\\x.txt", "//unc/share/x",
        "a/../b", "a/./b", "a//b", "a /b.txt", "a./b.txt", "x" * 256 + "/a.txt",
        "子" * 86, "archive/NUL.txt", "file.txt:stream", "a\x00b",
    )
    reasons = [validate_entry_name(name) for name in names]
    assert reasons[:5] == [None] * 5 and all(reasons[5:])
    header = {"format": manifest.MANIFEST_FORMAT, "format_version": manifest.MANIFEST_FORMAT_VERSION}
    body = dict(header, roots=["Example", 3], file_count=True, total_bytes=123, hints=[
        {"path": "Example/a", "plugin": "Example", "kind": "user_data"},
        {"kind": "config", "path": 3}, {"kind": "regenerable"}, {"kind": "unknown"}, None,
    ])
    parsed = [manifest.parse_manifest(raw) for raw in (
        b"\xff", "[]", "{", json.dumps(dict(header, format_version=True)),
        json.dumps(dict(header, format="unknown")), json.dumps(header),
        json.dumps(body).encode("utf8"),
    )]
    assert parsed[:5] == [None] * 5
    assert parsed[-1]["file_count"] == 0 and parsed[-1]["roots"] == ["Example"]
    assert len(parsed[-1]["hints"]) == 3
    return [manifest.BACKUP_MANIFEST_NAME, parsed, reasons]


def directory_cases(root, stats):
    folder = root / "statistics"
    folder.mkdir()
    for name in (".hidden", *stats.SKIP_DIR_NAMES):
        (folder / name).mkdir()
        (folder / name / "ignored").write_bytes(b"ignored")
    (folder / "nested").mkdir()
    (folder / "nested" / "中文.txt").write_bytes(b"abc")
    (folder / "zero").touch()
    now = 100.0
    with patch.object(stats, "time", SimpleNamespace(monotonic=lambda: now)):
        values = [stats.dir_stats(folder), stats.dir_stats(folder / "missing")]
        (folder / "more").write_bytes(b"12345")
        values.append(stats.dir_stats(folder))
        stats.clear_dir_stats_cache()
        values.append(stats.dir_stats(folder))
        (folder / "more").write_bytes(b"1")
        now += 60
        values.append(stats.dir_stats(folder))
    assert values == [(3, 2), (0, 0), (3, 2), (8, 3), (4, 3)], values
    return values


def check_links(root, stats, denied):
    from gsuid_core.data_store import backup_path
    from gsuid_core.utils.backup import backup_core, backup_files, restore
    from service_settings import management_scope

    outside = root.parent / "outside-fixture"
    outside.mkdir()
    (outside / "foreign").write_bytes(b"foreign")
    directory = root / "links"
    directory.mkdir()
    (directory / "alias").hardlink_to(outside / "foreign")
    redirect = directory / "redirect"
    if os.name == "nt":
        from _winapi import CreateJunction

        CreateJunction(str(outside), str(redirect))
    else:
        redirect.symlink_to(outside, target_is_directory=True)
    try:
        assert stats.dir_stats(directory) == (0, 0)
        denied(lambda: stats.dir_stats(redirect))
        with management_scope(writable=True):
            from gsuid_core.webconsole import backup_api as api

            assert not api.list_backup_dir("Example/links")["children"]
            denied(lambda: api.list_backup_dir("Example/links/redirect"))
            denied(lambda: api.list_backup_dir(".", root=outside))
            for target in (directory, directory / "alias", redirect / "foreign"):
                forbidden_archive(lambda: backup_core.copy_and_rebase_paths([target], "link"))
                relative = target.relative_to(root.parent).as_posix()
                if target != directory:
                    assert_invalid(make_zip(backup_path / "link.zip", [(relative, b"changed")]))
            stale = backup_path / "expired-2000-01-01"
            stale.mkdir()
            (stale / "file").touch()
            (stale / "alias").hardlink_to(outside / "foreign")
            denied(backup_core.remove_old_backups)
            assert (stale / "file").exists() and not backup_core.backup_task_lock.locked()
            (backup_files.LOG_PATH / "linked.log").hardlink_to(outside / "foreign")
            denied(backup_files.clean_log)
            uid, _, _ = restore.init_upload("link.zip", 3)
            part = restore.upload_session(uid)["path"]
            alias = outside / "alias"
            alias.hardlink_to(part)
            denied(lambda: restore.complete_upload(uid))
            alias.unlink()
            uploads_dir = backup_path / ".uploads"
            held = uploads_dir.rename(backup_path / ".held")
            redirect.rename(uploads_dir)
            try:
                denied(lambda: restore.init_upload("link.zip", 3))
                denied(lambda: restore.upload_session(uid))
                denied(lambda: restore.complete_upload(uid))
            finally:
                uploads_dir.rename(redirect)
                held.rename(uploads_dir)
        assert (outside / "foreign").read_bytes() == b"foreign"
    finally:
        if os.name == "nt":
            redirect.rmdir()
        else:
            redirect.unlink()


async def exercise(worker, *, links=False):
    sys.addaudithook(offline)
    here = Path.cwd()
    if worker:
        sys.path.insert(0, str(worker))
        import sayu_compat
        from plugin_runtime import PluginRuntime
        from port_errors import Unsupported
        from service_settings import management_scope

        data = here / "data"
        source = here / "source"
        plugin = source / "Example"
        plugin.mkdir(parents=True)
        (plugin / "__init__.py").touch()
        sayu_compat.install("Example", "eg", data, source_root=source, runtime_mode="package")
        runtime = PluginRuntime(data)
        runtime.install(source, "Example")
    else:
        sys.path.insert(0, str(here))

    from gsuid_core.data_store import get_res_path
    from gsuid_core.utils.backup import dir_stats as stats
    from gsuid_core.utils.backup.backup_files import backup_file, clear_path_all_file

    root = get_res_path("Example")
    details = metadata()
    sizes = directory_cases(root, stats)
    with management_scope(writable=True) if worker else nullcontext():
        tree = await tree_cases(root, bool(worker))
        archives = await common_cases(root)
        chunks = await uploads()
        expired = retention()
    directory = root / "copies"
    directory.mkdir(parents=True)
    source = root / "test.multi.txt"
    today = date.today()

    def dated(days):
        day = today - timedelta(days=days)
        return directory / f"test.multi_BAK_{day:%Y_%d_%b}.txt"

    for days in (2, 5, 6):
        dated(days).write_bytes(b"old")
    source.write_bytes(b"first")
    assert await backup_file(source, directory) is None
    assert dated(0).read_bytes() == b"first" and not dated(5).exists()
    source.write_bytes(b"second")
    assert await backup_file(source, directory, 2) is None
    assert dated(0).read_bytes() == b"second" and not dated(2).exists()
    assert dated(6).read_bytes() == b"old"
    errors = []
    for src, dest in ((root / "missing", directory), (source, root / "missing")):
        try:
            await backup_file(src, dest)
        except FileNotFoundError as exc:
            errors.append(type(exc).__name__)
        else:
            raise AssertionError("missing path accepted")
    await backup_file(source, directory, 0)
    assert list(directory.iterdir()) == [dated(6)]
    files = cleanup(clear_path_all_file, root / "test")
    assert files == [["b.png", "nested.jpg", "nested.jpg/c.jpg"], ["b.png", "nested.jpg"]]
    if worker:
        await loader_cases(root)
        uid = await guards()

        async def denied(src, dest):
            try:
                await backup_file(src, dest)
            except Unsupported:
                return
            raise AssertionError("unexpected backup permission")

        for path, pattern in ((here, "*"), (root, "*"), (root / "test", "../*")):
            try:
                clear_path_all_file(path, pattern)
            except Unsupported:
                continue
            raise AssertionError("unexpected cleanup permission")
        await denied(plugin / "__init__.py", directory)
        await denied(source, here)
        await denied(source, directory / ".." / "copies")
        await denied(root / "credentials:stream", directory)

        def forbidden(operation):
            try:
                operation()
            except Unsupported:
                return
            raise AssertionError("unexpected directory statistics access")

        for path in (here, root.parent, root / ".." / "Example", root / "name:stream"):
            forbidden(lambda: stats.dir_stats(path))
        from gsuid_core.webconsole import backup_api as api

        forbidden(lambda: api.list_backup_dir("Example"))
        forbidden(api._hint_entries)
        with management_scope(writable=True):
            forbidden(lambda: api.list_backup_dir("outside-fixture"))
            assert (await api.get_backup_file_tree("../outside"))["status"] == 1
        if links:
            check_links(root, stats, forbidden)
        folder = root / "statistics"
        assert stats.dir_stats(folder) == (4, 3)
        (folder / "more").write_bytes(b"changed")
        await retire_while_packing(runtime)
        await denied(source, directory)
        forbidden(lambda: stats.dir_stats(folder))
        forbidden(stats.clear_dir_stats_cache)
        from gsuid_core.utils.backup import backup_core as retired
        from gsuid_core.utils.backup import backup_files, restore

        sayu_compat.install("Example", "eg", data, source_root=plugin.parent, runtime_mode="package")
        fresh = PluginRuntime(data)
        fresh.install(plugin.parent, "Example")
        try:
            from gsuid_core.utils.backup import dir_stats as reopened

            assert reopened is not stats and reopened.dir_stats(folder) == (10, 3)
            forbidden(lambda: stats.dir_stats(folder))
            with management_scope(writable=True):
                from gsuid_core.data_store import backup_path
                from gsuid_core.utils.backup import restore as current

                archive = backup_path / "legacy.zip"
                forbidden(lambda: api.list_backup_dir("Example"))
                forbidden(api._hint_entries)
                forbidden_archive(lambda: retired.copy_and_rebase_paths([root]))
                forbidden_archive(lambda: restore.preview_restore(archive))
                forbidden_archive(lambda: restore.apply_restore(archive, "skip", ""))
                forbidden_archive(retired.remove_old_backups)
                forbidden_archive(backup_files.clean_log)
                forbidden_archive(lambda: restore.init_upload("retired.zip", 3))
                forbidden_archive(lambda: restore.upload_session(uid))
                forbidden_archive(lambda: restore.complete_upload(uid))
                await denied_async(restore.append_upload_chunk(uid, 0, pieces(b"abc")))
                assert current.upload_session(uid) is None
                assert current.preview_restore(archive)["can_restore"]
        finally:
            await fresh.stop()
    return dict(errors=errors, remaining=files, retained=dated(6).name, metadata=details, sizes=sizes,
                archives=archives, uploads=chunks, retention=expired, tree=tree)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--worker-sha256", required=True)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--links", action="store_true", help="Create private hardlink and directory link fixtures")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--side", choices=("loader", "native"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    worker = args.worker.resolve()
    if sha256(worker.read_bytes()).hexdigest() != args.worker_sha256:
        parser.error("worker hash mismatch")
    if args.side:
        result = asyncio.run(exercise(worker if args.side == "loader" else None, links=args.links))
    else:
        result = dict(reference=COMMIT, worker_sha256=args.worker_sha256, links=args.links)
        with tempfile.TemporaryDirectory() as tmp:
            for side in ("native", "loader"):
                work = Path(tmp) / side
                work.mkdir()
                if side == "native":
                    result.update(copy_reference(args.reference.resolve(), work))
                output = work / "result.json"
                python = sys.executable if side == "native" else str(args.loader_python.resolve())
                subprocess.run([python, "-IB", "-X", "utf8", __file__, "--side", side,
                                *(["--links"] if args.links else []),
                                "--worker", str(worker), "--worker-sha256", args.worker_sha256,
                                "--output", str(output)], cwd=work, timeout=120, check=True)
                result[side] = json.loads(output.read_bytes())
        if result["native"] != result["loader"]:
            for name, native in result["native"].items():
                actual = result["loader"][name]
                if native != actual:
                    if name == "archives":
                        for field, expected in native.items():
                            assert expected == actual[field], (field, expected, actual[field])
                    raise AssertionError(f"backup differences in {name}")
            raise AssertionError("unexpected Loader backup observations")
    args.output.write_text(json.dumps(result, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
