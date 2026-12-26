"""SQLite maintenance for the current startup task's lifecycle database only."""

from contextlib import closing
from datetime import datetime
from hashlib import file_digest, sha256
import os
from pathlib import Path, PureWindowsPath
import sqlite3
import stat
import sys
from tempfile import TemporaryDirectory
import threading
import time

from plugin_data_store import DIRECTORIES
from port_errors import Unsupported


def _sidecars(path):
    return tuple(path.with_name(path.name + suffix) for suffix in ("-wal", "-shm", "-journal"))


def _verify_snapshot(path):
    # Standalone snapshots must pass inspection without sidecars or file creation.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise sqlite3.DatabaseError("SQLite snapshot failed integrity check")


def _backup(source, output):
    """Include committed WAL pages. Bound retries if a writer holds an exclusive lock."""
    deadline = time.monotonic() + 5

    def progress(status, remaining, total):
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and time.monotonic() >= deadline:
            raise sqlite3.OperationalError("SQLite snapshot source is busy")

    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as reader:
        with closing(sqlite3.connect(output)) as writer:
            reader.backup(writer, pages=500, progress=progress, sleep=0.05)
            if writer.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise sqlite3.DatabaseError("SQLite snapshot requires a standalone database")
    _verify_snapshot(output)


class SQLiteMaintenance:
    def __init__(self, scope):
        self.scope = scope
        self.data = scope.primary.root.parent
        self.identity = self.data.lstat()
        self.thread = threading.get_ident()
        self.backups = scope.resources / DIRECTORIES["backup_path"]
        self.statistics = scope.resources / "GsCore" / "global"

    def check(self):
        from service_settings import _grant

        grant = _grant.get()
        shutdown = getattr(sys.modules.get("gsuid_core.shutdown"), "shutdown_event", None)
        if (self.thread != threading.get_ident() or sys.modules.get(self.scope.api.__name__) is not self.scope.api
                or grant is None or not grant.writable or (shutdown is not None and shutdown.is_set())):
            raise Unsupported("SQLite maintenance requires the active startup task")
        self.scope.lifecycle()
        if (self.scope.resources != self.data / "resources" or self.data.resolve() != self.data
                or not os.path.samestat(self.identity, self.data.lstat())):
            raise Unsupported("SQLite profile changed")

    def _exists(self, path, *, directory=False):
        """Inspect a private path without following a redirected parent."""
        from gsuid_core.utils.path_safety import is_safe_relpath

        if not path.is_relative_to(self.data):
            raise Unsupported("expected a private SQLite path")
        rel = path.relative_to(self.data)
        if not is_safe_relpath(rel.as_posix()) or any(
            "\\" in part or part.endswith((".", " ")) or PureWindowsPath(part).is_reserved()
            for part in rel.parts
        ):
            raise Unsupported("unsafe SQLite path")
        current = self.data
        for part in rel.parts:
            current /= part
            try:
                info = current.lstat()
            except FileNotFoundError:
                return False
            if current != path or directory:
                valid = stat.S_ISDIR(info.st_mode)
            else:
                valid = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            if not valid or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise Unsupported("linked or special SQLite path")
        return True

    def _store(self, logical):
        self.check()
        bind = next((b for b in self.scope.api.iter_database_binds() if b.db_path == logical), None)
        if bind is None or bind in self.scope.overrides:
            raise Unsupported("expected a registered logical SQLite path")
        return self.scope.resolve(bind=bind)

    def startup(self):
        self.apply_pending_db_restore()
        if not self._exists(self.statistics, directory=True):
            self.statistics.mkdir(parents=True, exist_ok=True)

    def _marker(self, store, path):
        # A pending resource alone is never authority to import a database. Keep
        # verified digests with the originating store, outside restorable resources.
        identity = repr((store.plugin, store.database.name)).encode()
        with path.open("rb") as handle:
            digest = file_digest(handle, lambda: sha256(identity)).hexdigest()
        return store.root / ("snapshot-" + digest)

    def _destination(self, store, dest):
        if (not dest.is_relative_to(self.backups) or dest.suffix.lower() not in {".db", ".sqlite", ".sqlite3", ".db3"}
                or dest.relative_to(self.backups).parts[0].casefold() == ".uploads"):
            raise Unsupported("snapshot destination must be a private SQLite backup")
        for bind in self.scope.api.iter_database_binds():
            for path in (bind.db_path, *_sidecars(bind.db_path)):
                if dest.is_relative_to(path) or path.is_relative_to(dest):
                    raise Unsupported("snapshot conflicts with a registered database")
        if self._exists(dest):
            top = dest.relative_to(self.backups).parts[0].casefold()
            if top.startswith("pre-restore-db-") or not self._exists(self._marker(store, dest)):
                raise Unsupported("cannot overwrite an unrelated or pre-restore backup")
        if any(self._exists(side) for side in _sidecars(dest)):
            raise Unsupported("snapshot destination has SQLite sidecars")

    def sqlite_consistent_snapshot(self, src: Path, dest: Path) -> None:
        """Export the same lifecycle store visible through this startup task's engine."""
        store = self._store(src)
        if src == dest:
            raise RuntimeError("snapshot destination must differ from source")
        if not store.database.initialized:
            raise Unsupported("SQLite database is not initialized")
        self._snapshot(store, Path(dest))

    def _snapshot(self, store, dest):
        source = store.root / "schema.sqlite3"
        if not self._exists(source) or self._exists(store.database.db_path):
            raise Unsupported("missing or ambiguous lifecycle database")
        for side in _sidecars(source):
            self._exists(side)
        self._destination(store, dest)
        with TemporaryDirectory(dir=store.root) as folder:
            output = Path(folder) / "snapshot.sqlite3"
            _backup(source, output)
            self.check()
            self._destination(store, dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            marker = self._marker(store, output)
            if not self._exists(marker):
                marker.touch(exist_ok=False)
            output.replace(dest)

    def apply_pending_db_restore(self, db_path: Path | None = None, *, archive_tag: str | None = None) -> None:
        """Apply a verified lifecycle backup before opening the store for the first time."""
        store = self._store(self.scope.primary.database.db_path if db_path is None else db_path)
        logical = store.database.db_path
        pending = logical.with_name(logical.name + ".restore-pending")
        if self._exists(pending):
            tag = None if db_path is None else (archive_tag or logical.stem)
            self._restore(store, pending, tag)

    def _restore(self, store, pending, tag):
        logical = store.database.db_path
        target = store.root / "schema.sqlite3"
        exists = self._exists(target)
        if (store.opened or store.owner_files() or self._exists(logical)
                or any(self._exists(p) for p in (*_sidecars(target), *_sidecars(pending), *_sidecars(logical)))):
            raise Unsupported("cannot restore an open, split or ambiguous database")
        marker = self._marker(store, pending)
        if not self._exists(marker):
            raise Unsupported("pending file is not a verified backup of this lifecycle database")
        _verify_snapshot(pending)
        if exists:
            from gsuid_core.utils.path_safety import is_safe_filename

            if tag is not None and not is_safe_filename(tag):
                raise Unsupported("unsafe database archive tag")
            prefix = "pre-restore-db-" + (f"{tag}-" if tag is not None else "")
            archive = self.backups / (prefix + datetime.now().strftime("%Y%m%d-%H%M%S"))
            if self._exists(archive / logical.name):
                raise Unsupported("pre-restore backup already exists")
            self._snapshot(store, archive / logical.name)
        self.check()
        if not self._exists(pending) or self._marker(store, pending) != marker:
            raise Unsupported("pending SQLite backup changed")
        pending.replace(target)

    def move_database(self):
        """Archive historical statistics without adopting an unsplit native database."""
        self.check()
        old = self.data / "GsData.db"
        if self._exists(old) and not self._exists(self.scope.primary.root / "schema.sqlite3"):
            self._restore(self.scope.primary, old, None)
        if not self._exists(self.statistics, directory=True):
            return
        archive = self.statistics / "_legacy_backup"
        sources = sorted(self.statistics.glob("*.json"))
        for source in sources:
            if not self._exists(source):
                raise Unsupported("legacy statistics file changed")
        for source in sources:
            dest = archive / source.name
            if self._exists(dest):
                dest = archive / f"{source.stem}_{int(time.time())}{source.suffix}"
                if self._exists(dest):
                    raise Unsupported("legacy statistics archive already exists")
            archive.mkdir(exist_ok=True)
            source.rename(dest)
