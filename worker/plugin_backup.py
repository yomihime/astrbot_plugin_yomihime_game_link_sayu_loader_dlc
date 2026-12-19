"""Backup helpers confined to the active plugin's private resources."""

import asyncio
from datetime import date, timedelta
from pathlib import Path, PureWindowsPath
import sys

from plugin_backup_archive import PrivateArchives, staged_file
from plugin_backup_retention import PrivateRetention
from port_errors import Unsupported


def install_backup(package, data, plugin, orm):
    resources = Path(data).resolve() / "resources"
    root = resources / plugin

    def check_file(path):
        check_active()
        target = namespace._archives._path(path)
        if target == root or target.is_dir():
            raise Unsupported("backup requires a private non-database resource")

    async def copy_and_expire(source, target, expired):
        for item in (source, target, expired):
            check_file(item)
        with source.open("rb") as src, staged_file(target) as dst:
            while chunk := src.read(256 * 1024):
                await asyncio.sleep(0)
                check_file(target)
                dst.write(chunk)
            check_file(target)
        check_file(expired)
        expired.unlink(missing_ok=True)

    async def backup_file(file_path, backup_path, backup_day=5):
        source = file_path.absolute()
        directory = backup_path.absolute()
        today = date.today()

        def dated(day):
            return directory / f"{source.stem}_BAK_{day:%Y_%d_%b}{source.suffix}"

        await copy_and_expire(source, dated(today), dated(today - timedelta(days=backup_day)))

    def clear_path_all_file(path, pattern="*"):
        check_active()
        directory = namespace._archives._path(path)
        parts = PureWindowsPath(pattern)
        if (
            not orm.live()
            or root.resolve() != root
            or not directory.is_relative_to(root)
            or directory == root
            or parts.anchor
            or ".." in parts.parts
        ):
            raise Unsupported("cache cleanup outside the current plugin resources")
        from gsuid_core.logger import logger

        files = [namespace._archives._path(file) for file in directory.glob(pattern)]
        for file in files:
            check_active()
            try:
                file.unlink()
            except OSError as exc:
                logger.warning(
                    "Could not clear cached file", file=file.name, error=exc.strerror
                )

    def check_active():
        shutdown = getattr(sys.modules.get("gsuid_core.shutdown"), "shutdown_event", None)
        if (sys.modules.get(namespace.__name__) is not namespace or not orm.live()
                or (shutdown is not None and shutdown.is_set()) or root.parent != resources or root.name != plugin):
            raise Unsupported("backup belongs to a stopped generation")

    def check_stats(path):
        from gsuid_core.utils.path_safety import is_safe_relpath

        check_active()
        path = Path(path).absolute()
        if (not path.is_relative_to(root)
                or (path != root and not is_safe_relpath(path.relative_to(root).as_posix()))
                or path.resolve() != path or path.is_symlink() or path.is_junction()):
            raise Unsupported("backup statistics require private plugin resources")
        return path

    for name in ("hints", "backup_core", "zip_manifest", "restore", "dir_stats"):
        sys.modules.pop("gsuid_core.utils.backup." + name, None)
    namespace = package("gsuid_core.utils.backup", Path(__file__).parent / "plugin_backup_ports")
    namespace._check_active = check_active
    namespace._check_stats = check_stats
    namespace._archives = PrivateArchives(root, check_active)
    retention = PrivateRetention(namespace._archives)
    from gsuid_core.utils.backup import backup_core

    backup_core.backup_path = namespace._archives.directory
    backup_core.backup_task_lock = namespace._archives.lock
    backup_core.write_backup_zip = namespace._archives.write_backup_zip
    backup_core.copy_and_rebase_paths = namespace._archives.copy_and_rebase_paths
    backup_core.backup_and_package = namespace._archives.backup_and_package
    backup_core.remove_old_backups = retention.remove_old_backups
    files = package("gsuid_core.utils.backup.backup_files")
    files.LOG_PATH = retention.logs
    files.error_mark_path = retention.reports
    files.clean_log = retention.clean_log
    files.clear_path_all_file = clear_path_all_file
    files.backup_file = backup_file
