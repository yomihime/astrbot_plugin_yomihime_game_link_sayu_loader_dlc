"""Dated file backups and cleanup within the current plugin's private resources."""

from datetime import date, timedelta
from pathlib import Path, PureWindowsPath
from shutil import copyfileobj
import sys
from tempfile import NamedTemporaryFile

from plugin_resource_mirror import settle_thread
from port_errors import Unsupported


def install_backup(package, data, plugin, orm):
    root = Path(data).resolve() / "resources" / plugin

    def check_file(path):
        from gsuid_core.utils.database.base_models import is_live_sqlite, is_live_sqlite_sidecar
        from gsuid_core.utils.path_safety import is_safe_relpath

        if (not orm.live() or not path.is_relative_to(root)
                or not is_safe_relpath(path.relative_to(root).as_posix())
                or path.resolve() != path or path.is_symlink()
                or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1))
                or is_live_sqlite(path) or is_live_sqlite_sidecar(path)):
            raise Unsupported("backup requires a private non-database resource")

    def copy_and_expire(source, target, expired):
        for item in (source, target, expired):
            check_file(item)
        pending = None
        try:
            with source.open("rb") as src, NamedTemporaryFile(dir=target.parent, delete=False) as dst:
                pending = Path(dst.name)
                copyfileobj(src, dst)
            check_file(target)
            pending.replace(target)
            pending = None
            check_file(expired)
            expired.unlink(missing_ok=True)
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)

    async def backup_file(file_path, backup_path, backup_day=5):
        source = file_path.absolute()
        directory = backup_path.absolute()
        today = date.today()

        def dated(day):
            return directory / f"{source.stem}_BAK_{day:%Y_%d_%b}{source.suffix}"

        await settle_thread(copy_and_expire, source, dated(today), dated(today - timedelta(days=backup_day)))

    def clear_path_all_file(path, pattern="*"):
        directory = Path(path).resolve()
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

        for file in directory.glob(pattern):
            if not file.resolve().is_relative_to(directory):
                raise Unsupported("cache entry outside the selected directory")
            try:
                file.unlink()
            except OSError as exc:
                logger.warning(
                    "Could not clear cached file", file=file.name, error=exc.strerror
                )

    sys.modules.pop("gsuid_core.utils.backup.hints", None)
    sys.modules.pop("gsuid_core.utils.backup.backup_core", None)
    package("gsuid_core.utils.backup", Path(__file__).parent / "plugin_backup_ports")
    files = package("gsuid_core.utils.backup.backup_files")
    files.clear_path_all_file = clear_path_all_file
    files.backup_file = backup_file
