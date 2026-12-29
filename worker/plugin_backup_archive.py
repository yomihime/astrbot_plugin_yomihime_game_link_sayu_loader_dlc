"""Managed backup ZIPs for one plugin's resource subtree."""

import asyncio
from contextlib import closing, contextmanager
from datetime import datetime
import json
import os
from pathlib import Path, PureWindowsPath
import shutil
import stat
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
import threading
import zipfile

from plugin_data_store import DIRECTORIES, PATHS
from port_errors import Unsupported


_CHUNK = 256 * 1024
_DATABASE = (".sqlite", ".sqlite3", ".db", ".db3", "-wal", "-shm", "-journal", ".restore-pending")
_RESERVED = {p.split("/")[0].casefold() for p in (*DIRECTORIES.values(), *PATHS.values())}


def _check_regular(handle):
    if os.fstat(handle.fileno()).st_nlink != 1 or handle.read(16) == b"SQLite format 3\x00":
        raise Unsupported("database or linked resource in backup")
    handle.seek(0)


def _finish(stream):
    while True:
        try:
            next(stream)
        except StopIteration as done:
            return done.value


@contextmanager
def staged_file(target, suffix=""):
    """Publish only the private file we created, even across an async yield."""
    parent = target.parent.lstat()
    handle = NamedTemporaryFile(dir=target.parent, suffix=suffix, delete=False)
    temporary = Path(handle.name)
    identity = temporary.lstat()

    def same_file():
        try:
            return (os.path.samestat(parent, target.parent.lstat())
                    and os.path.samestat(identity, temporary.lstat()))
        except FileNotFoundError:
            return False

    try:
        with handle:
            yield handle
        if not same_file() or temporary.lstat().st_nlink != 1:
            raise Unsupported("backup staging file changed")
        temporary.replace(target)
    finally:
        if same_file():
            temporary.unlink()


class PrivateArchives:
    def __init__(self, root, check_active):
        from service_settings import _active_profile

        self.root = root
        self.data = root.parent.parent
        self.identity = self.data.stat()
        self.directory = root.parent / DIRECTORIES["backup_path"]
        self.check_active = check_active
        self.profile = _active_profile
        self.thread = threading.get_ident()
        self.lock = threading.Lock()

    def check(self):
        from plugin_bindings import _current
        from service_settings import _active_profile, _grant

        self.check_active()
        grant = _grant.get()
        if (threading.get_ident() != self.thread or self.profile is None or self.profile is not _active_profile
                or not grant or not grant.writable or grant.profile is not self.profile or _current.get() is not None
                or self.root.name.casefold() in _RESERVED):
            raise Unsupported("archives require this plugin's active management context")
        self.profile._authorize()
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        if task is not None and task.cancelling():
            raise asyncio.CancelledError

    def _path(self, path, *, archive=False):
        path = Path(path).absolute()
        if self.root.name.casefold() in _RESERVED:
            raise Unsupported("plugin root overlaps a framework resource")
        if archive:
            if path.parent != self.directory or path.suffix.lower() != ".zip":
                raise Unsupported("expected a private backup ZIP")
        elif not path.is_relative_to(self.root):
            raise Unsupported("resource outside the current plugin")
        return self.private_path(path)

    def private_path(self, path, *, upload_part=False):
        """Check a selected worker path before descending, including Windows junctions."""
        from gsuid_core.utils.backup.restore import validate_entry_name
        from gsuid_core.utils.database.base_models import is_live_sqlite, is_live_sqlite_sidecar

        if (not path.is_relative_to(self.data) or not os.path.samestat(self.identity, self.data.lstat())
                or self.data.resolve() != self.data):
            raise Unsupported("backup storage changed")
        rel = path.relative_to(self.data)
        if validate_entry_name(rel.as_posix()) or any(
            "\\" in part or PureWindowsPath(part).is_reserved() or part.casefold().endswith(_DATABASE)
            for part in rel.parts
        ):
            raise Unsupported("invalid or reserved resource name")
        current = self.data
        for part in rel.parts:
            current /= part
            try:
                info = current.lstat()
            except (FileNotFoundError, NotADirectoryError):
                break
            if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or not (stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1))):
                raise Unsupported("linked or special backup resource")
        if is_live_sqlite(path) or is_live_sqlite_sidecar(path):
            raise Unsupported("live databases cannot be archived or restored")
        # A partial upload can contain any prefix. Validate its header at
        # completion so one malformed upload cannot block subsequent sessions.
        if not upload_part and path.is_file():
            with path.open("rb") as handle:
                _check_regular(handle)
        return path

    def check_entries(self, entries):
        from gsuid_core.utils.backup.restore import RestoreError
        from gsuid_core.utils.zip_safe import MAX_MEMBERS, MAX_TOTAL_BYTES

        self.check()
        if (len(entries) > MAX_MEMBERS or any(type(e["size"]) is not int or e["size"] < 0 for e in entries)
                or sum(e["size"] for e in entries) > MAX_TOTAL_BYTES):
            raise RestoreError("备份条目数量或大小超出限制")

    def rejection(self, entry):
        from gsuid_core.utils.backup.restore import _entry_body
        from gsuid_core.utils.backup.zip_manifest import BACKUP_MANIFEST_NAME

        body = _entry_body(entry["path"])
        if body == BACKUP_MANIFEST_NAME:
            if entry["is_dir"] or entry["is_symlink"] or entry["encrypted"]:
                return "备份清单条目非法"
            return None
        if body.split("/", 1)[0] == self.directory.name:
            return "落在备份目录内"
        try:
            target = self._path(self.root.parent / body)
            if target == self.root and not entry["is_dir"]:
                return "插件资源根目录不可覆盖"
        except (Unsupported, OSError):
            return "仅可还原当前插件的普通资源文件"
        return None

    @contextmanager
    def open_zip(self, zip_path):
        from gsuid_core.utils.backup import restore
        from gsuid_core.utils.backup.zip_manifest import BACKUP_MANIFEST_NAME
        from gsuid_core.utils.zip_safe import MAX_UPLOAD_BYTES

        self.check()
        path = self._path(zip_path, archive=True)
        if path.stat().st_size > MAX_UPLOAD_BYTES:
            raise restore.RestoreError("备份包超出大小限制")
        with zipfile.ZipFile(path) as zf:
            entries = [restore._entry_from_zipinfo(i) for i in zf.infolist()]
            self.check_entries(entries)
            manifest_seen = False
            for info, entry in zip(zf.infolist(), entries):
                kind = stat.S_IFMT(info.external_attr >> 16)
                if ("\x00" in info.orig_filename or kind not in (0, stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK)
                        or (info.is_dir() and info.file_size) or (kind == stat.S_IFDIR and not info.is_dir())):
                    raise restore.RestoreError("非法备份条目")
                if info.filename == BACKUP_MANIFEST_NAME:
                    if manifest_seen or self.rejection(entry) or info.file_size > restore.UPLOAD_CHUNK_SIZE:
                        raise restore.RestoreError("备份清单条目非法")
                    manifest_seen = True
            yield zf

    def _members(self, roots):
        pending = list(reversed(roots))
        seen = set()
        while pending:
            self.check()
            path = self._path(pending.pop())
            name = path.relative_to(self.root.parent).as_posix()
            if name.casefold() in seen:
                raise Unsupported("ambiguous archive paths")
            seen.add(name.casefold())
            if path.is_dir():
                # Match os.walk's file-first traversal and preserve the
                # filesystem order used by the native conflict list.
                dirs, files = [], []
                with os.scandir(path) as children:
                    for child in children:
                        group = dirs if child.is_dir(follow_symlinks=False) else files
                        group.append(Path(child.path))
                pending.extend(reversed(dirs))
                pending.extend(reversed(files))
                yield path, name + "/"
            else:
                yield path, name

    def _fill(self, zf, paths, file_id):
        from gsuid_core.utils.backup.hints import get_backup_hints
        from gsuid_core.utils.backup.zip_manifest import (
            BACKUP_MANIFEST_NAME, MANIFEST_FORMAT, MANIFEST_FORMAT_VERSION,
        )
        from gsuid_core.utils.zip_safe import MAX_MEMBERS, MAX_TOTAL_BYTES
        from gsuid_core.version import __version__

        selected = dict.fromkeys(self._path(p) for p in paths)
        if not selected:
            raise Unsupported("no private backup sources selected")
        sources = [p for p in selected if not any(parent in selected for parent in p.parents)]
        roots = [p.relative_to(self.root.parent).as_posix() for p in sources]
        total = count = 0
        for index, (path, name) in enumerate(self._members(sources), 1):
            if index >= MAX_MEMBERS:
                raise Unsupported("too many files in resource backup")
            yield
            self.check()
            self._path(path)
            if name.endswith("/"):
                zf.writestr(name, b"")
                continue
            info = zipfile.ZipInfo.from_file(path, name)
            info.compress_type = zipfile.ZIP_DEFLATED
            with path.open("rb") as src, zf.open(info, "w") as dst:
                _check_regular(src)
                while chunk := src.read(_CHUNK):
                    self.check()
                    total += len(chunk)
                    if total > MAX_TOTAL_BYTES:
                        raise Unsupported("resource backup exceeds the extraction limit")
                    dst.write(chunk)
                    yield
            count += 1
        self.check()
        hints = [{"path": h.rel, "plugin": h.plugin, "kind": h.kind} for h in get_backup_hints()
                 if any(h.rel == root or h.rel.startswith(root + "/") for root in roots)]
        manifest = dict(format=MANIFEST_FORMAT, format_version=MANIFEST_FORMAT_VERSION,
                        created_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                        core_version=__version__, platform=sys.platform, file_id=file_id, roots=roots,
                        hints=hints, file_count=count, total_bytes=total)
        from gsuid_core.utils.backup.restore import UPLOAD_CHUNK_SIZE

        metadata = json.dumps(manifest, ensure_ascii=False, indent=2).encode()
        if len(metadata) > UPLOAD_CHUNK_SIZE or total + len(metadata) > MAX_TOTAL_BYTES:
            raise Unsupported("backup metadata exceeds the extraction limit")
        zf.writestr(BACKUP_MANIFEST_NAME, metadata, zipfile.ZIP_STORED)

    def _pack(self, paths, file_id, date_str):
        from gsuid_core.utils.zip_safe import MAX_UPLOAD_BYTES
        from gsuid_core.utils.path_safety import is_safe_filename

        self.check()
        if not is_safe_filename(file_id) or not is_safe_filename(date_str):
            raise Unsupported("invalid backup identifier")
        target = self._path(self.directory / f"{file_id}-{date_str}.zip", archive=True)
        code = -5
        try:
            self.directory.mkdir(exist_ok=True)
            code = -10
            with staged_file(target, ".zip.part") as handle:
                with zipfile.ZipFile(handle, "w", zipfile.ZIP_DEFLATED) as zf:
                    code = -6
                    yield from self._fill(zf, paths, target.stem)
                    code = -10
                self.check()
                self._path(target, archive=True)
                if handle.tell() > MAX_UPLOAD_BYTES:
                    raise Unsupported("backup ZIP exceeds the archive limit")
            return 0
        except (OSError, zipfile.BadZipFile):
            return code

    def _job(self, paths, file_id, date_str):
        from gsuid_core.utils.backup.dir_stats import clear_dir_stats_cache
        from gsuid_core.utils.plugins_config.gs_config import backup_config

        self.check()
        if not self.lock.acquire(blocking=False):
            return -7
        try:
            if paths is None:
                # Native defaults include core configuration and the live DB.
                # Only an explicitly private selection is eligible here.
                configured = backup_config.get_config("backup_dir").data
                paths = [self.root.parent / Path(p) for p in configured]
            code = yield from self._pack(paths, file_id, date_str)
            clear_dir_stats_cache()
            return code
        finally:
            self.lock.release()

    def write_backup_zip(self, paths_to_copy, file_id, date_str):
        return _finish(self._job(paths_to_copy, file_id, date_str))

    def _dated_job(self, paths, file_id):
        today = datetime.now().strftime("%Y-%m-%d")
        return self._job(paths, today if file_id is None else file_id.strip(), today)

    def copy_and_rebase_paths(self, _paths_to_copy=None, file_id=None):
        return _finish(self._dated_job(_paths_to_copy, file_id))

    async def backup_and_package(self, file_id=None):
        # Keep publication on this task. A detached compressor must never
        # replace an archive after cancellation or after the profile closes.
        with closing(self._dated_job(None, file_id)) as job:
            while True:
                try:
                    next(job)
                except StopIteration as done:
                    return done.value
                await asyncio.sleep(0)

    def _stage(self, zf, work, conflicts, mode):
        from gsuid_core.utils.backup import restore
        from gsuid_core.utils.backup.zip_manifest import BACKUP_MANIFEST_NAME

        changes = []
        for index, info in enumerate(zf.infolist()):
            if info.is_dir():
                continue
            body = restore._entry_body(info.filename)
            if body == BACKUP_MANIFEST_NAME:
                zf.read(info)  # Validate the metadata CRC before writing any payload.
                continue
            if mode == "skip" and body in conflicts:
                continue
            target = self._path(self.root.parent / body)
            staged = work / str(index)
            with zf.open(info) as source, staged.open("xb") as dest:
                while chunk := source.read(_CHUNK):
                    self.check()
                    if dest.tell() == 0 and chunk.startswith(b"SQLite format 3\x00"):
                        raise restore.RestoreError("不可还原数据库文件")
                    dest.write(chunk)
                if dest.tell() != info.file_size:
                    raise restore.RestoreError("备份条目长度不符")
            mtime = restore._zip_mtime(info)
            if mtime is not None:
                os.utime(staged, (mtime, mtime))
            changes.append((target, staged, body in conflicts))
        return changes

    def _preserve(self, conflicts):
        from gsuid_core.utils.backup.restore import RestoreError

        now = datetime.now()
        stem = now.strftime("pre-restore-%Y%m%d-%H%M%S")
        today = now.strftime("%Y-%m-%d")
        name = f"{stem}-{today}.zip"
        if self._path(self.directory / name, archive=True).exists():
            raise RestoreError("同名还原前备份已存在，请稍后重试")
        paths = [self.root.parent / name for name in conflicts]
        if _finish(self._pack(paths, stem, today)) != 0:
            raise RestoreError("覆盖前备份现有文件失败，已中止还原")
        return name

    def _publish(self, changes):
        from gsuid_core.utils.backup.restore import RestoreError

        undo = []
        try:
            for target, staged, existed in changes:
                self.check()
                if self._path(target).exists() != existed:
                    raise RestoreError("冲突列表已变化，请重新确认")
                target.parent.mkdir(parents=True, exist_ok=True)
                old = None
                if existed:
                    old = staged.with_suffix(".previous")
                    shutil.copy2(target, old)
                self.check()
                self._path(target)
                staged.replace(target)
                undo.append((target, old))
        except (OSError, RestoreError, Unsupported):
            for target, old in reversed(undo):
                self.check()
                self._path(target)
                if old is None:
                    target.unlink()
                else:
                    old.replace(target)
            raise

    def apply_restore(self, zip_path, mode, digest):
        from gsuid_core.utils.backup import restore
        from gsuid_core.utils.backup.dir_stats import clear_dir_stats_cache

        self.check()
        if mode not in ("overwrite", "skip"):
            raise restore.RestoreError("非法还原模式")
        if not self.lock.acquire(blocking=False):
            raise restore.RestoreError("已有备份或还原任务在进行，请稍后重试")
        try:
            with self.open_zip(zip_path) as zf:
                analysis = restore._analyze([restore._entry_from_zipinfo(i) for i in zf.infolist()])
                if (analysis.rejected_count or analysis.type_conflict_count or analysis.pending_db
                        or shutil.disk_usage(self.root.parent).free < analysis.total_bytes):
                    raise restore.RestoreError("预检未通过：存在被拒绝条目、类型冲突或空间不足")
                conflicts = analysis.conflict_paths
                overwrite = mode == "overwrite"
                if overwrite and digest != restore._conflict_digest(conflicts):
                    raise restore.RestoreError("冲突列表已变化，请重新确认")
                with TemporaryDirectory(dir=self.directory) as folder:
                    changes = self._stage(zf, Path(folder), set(conflicts), mode)
                    saved = self._preserve(conflicts) if overwrite and conflicts else None
                    self._publish(changes)
                clear_dir_stats_cache()
                return dict(written=analysis.new_files, overwritten=len(conflicts) if overwrite else 0,
                            skipped=0 if overwrite else len(conflicts), pending_db=False, pre_restore_file=saved)
        finally:
            self.lock.release()
