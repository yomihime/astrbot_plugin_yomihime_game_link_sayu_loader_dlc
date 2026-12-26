"""Retention for private archives, local reports and the active profile's trace days."""

from datetime import date, datetime, timedelta

from plugin_data_store import DIRECTORIES
from port_errors import Unsupported


class PrivateRetention:
    def __init__(self, archives):
        from gsuid_core.logger import _trace

        self.archives = archives
        self.reports = archives.root.parent / DIRECTORIES["error_mark_path"]
        self.logs = self.reports.parent
        self.trace = _trace
        self.managed = getattr(_trace, "resources", None)

    def _remove(self, root, *, trace=False):
        # Validate the whole expired item before removing even its first file.
        # An unpacked backup can contain subdirectories, a trace day cannot.
        pending = [root]
        entries = []
        while pending:
            path = self.archives.private_path(pending.pop())
            if trace and path != root and (
                not path.is_file() or path.suffix != ".jsonl" and path.name not in {"count", "count.tmp"}
            ):
                raise Unsupported("unexpected trace day contents")
            if path.is_dir():
                pending.extend(path.iterdir())
            entries.append(path)
        for path in reversed(entries):
            self.archives.check()
            self.archives.private_path(path)
            if path.is_dir():
                path.rmdir()
            else:
                path.unlink()

    def remove_old_backups(self, days=30):
        from gsuid_core.logger import logger

        self.archives.check()
        folder = self.archives.private_path(self.archives.directory)
        if not folder.exists():
            return 0
        if not self.archives.lock.acquire(blocking=False):
            raise Unsupported("backup or restore is in progress")
        try:
            now = datetime.now()
            deleted = 0
            for item in folder.iterdir():
                if item.name.startswith(".") or len(item.stem) < 10:
                    continue
                try:
                    day = datetime.strptime(item.stem[-10:], "%Y-%m-%d")
                except ValueError:
                    continue
                if (now - day).days > days:
                    try:
                        self._remove(item)
                        deleted += 1
                    except OSError as exc:
                        logger.warning("Could not remove expired backup", error=exc.strerror)
            return deleted
        finally:
            self.archives.lock.release()

    def _purge_traces(self, root, cutoff):
        from gsuid_core.day_jsonl_store import _trace_day
        from gsuid_core.logger import logger

        if not self.archives.private_path(root).is_dir():
            return
        for child in root.iterdir():
            day = _trace_day(self.archives.private_path(child))
            if day is not None and day < cutoff:
                try:
                    self._remove(child, trace=True)
                except OSError as exc:
                    logger.warning("Could not remove expired trace", error=exc.strerror)

    def clean_log(self):
        from gsuid_core.logger import logger
        from gsuid_core.utils.plugins_config.gs_config import log_config

        self.archives.check()
        raw = log_config.get_config("ScheduledCleanLogDay").data
        try:
            days = int(str(raw).strip())
        except (TypeError, ValueError):
            days = 8
        if days <= 0:
            return
        self.trace.check_active()
        cutoff = (datetime.now() - timedelta(days=days)).timestamp()
        for root, pattern in ((self.logs, "*.log"), (self.reports, "error_report_*.json")):
            for path in self.archives.private_path(root).glob(pattern):
                try:
                    self.archives.check()
                    self.archives.private_path(path)
                    if (root == self.logs or path.is_file()) and path.stat().st_mtime < cutoff:
                        path.unlink()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    if root == self.logs:
                        raise
                    logger.warning("Could not remove expired report", error=exc.strerror)

        # Native trace days live alongside the logs. The worker also isolates
        # the managed trace archive by profile, outside ordinary resources.
        day_cutoff = date.today() - timedelta(days=days)
        for directory in (self.logs, self.managed):
            for name in ("http_traces", "traces"):
                self._purge_traces(directory / name, day_cutoff)
