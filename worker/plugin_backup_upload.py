"""In-process chunk uploads for a single generation's private archive directory."""

import asyncio
from dataclasses import dataclass
from datetime import date
import os
from pathlib import Path
import re
import secrets
import shutil
import threading
import time
import zipfile

from port_errors import Unsupported


_ID = re.compile(r"[0-9a-f]{32}")
_MISSING = "上传会话不存在"


@dataclass
class _Part:
    name: str
    path: Path
    declared: int
    identity: os.stat_result
    received: int = 0

    def verify(self, info):
        if (not os.path.samestat(self.identity, info) or info.st_nlink != 1
                or info.st_size != self.received):
            raise Unsupported("upload staging file changed")


class PrivateUploads:
    def __init__(self, archives, directory, chunk_size, stale_seconds):
        self.archives = archives
        self.directory = archives.directory / directory
        self.chunk_size = chunk_size
        self.stale_seconds = stale_seconds
        self.sessions = {}
        self.lock = threading.Lock()

    def _purge(self):
        cutoff = time.time() - self.stale_seconds
        for path in self.directory.glob("*.part"):
            if not _ID.fullmatch(path.stem):
                continue
            try:
                info = path.lstat()
                if info.st_mtime < cutoff and self.archives.private_path(path, upload_part=True).is_file():
                    if part := self.sessions.get(path.stem):
                        part.verify(info)
                    path.unlink()
            except OSError:
                continue
        for uid, part in list(self.sessions.items()):
            try:
                part.path.lstat()
            except FileNotFoundError:
                del self.sessions[uid]

    def init_upload(self, file_name, size):
        from gsuid_core.utils.path_safety import is_safe_filename
        from gsuid_core.utils.zip_safe import MAX_UPLOAD_BYTES

        self.archives.check()
        if not is_safe_filename(file_name) or not file_name.lower().endswith(".zip"):
            return "", 0, "非法文件名"
        if size <= 0:
            return "", 0, "文件为空"
        base = self.archives.private_path(self.archives.directory)
        if shutil.disk_usage(base).free < size:
            return "", 0, "磁盘空间不足"
        if type(size) is not int or size > MAX_UPLOAD_BYTES:
            return "", 0, "备份包超出大小限制"
        self.archives.private_path(self.directory).mkdir(exist_ok=True)
        self._purge()
        uid = secrets.token_hex(16)
        path = self.directory / f"{uid}.part"
        with path.open("xb") as handle:
            identity = os.fstat(handle.fileno())
        self.sessions[uid] = _Part(file_name, path, size, identity)
        return uid, self.chunk_size, ""

    def _get(self, upload_id):
        self.archives.check()
        part = self.sessions.get(upload_id) if _ID.fullmatch(upload_id) else None
        if part is not None:
            try:
                part.verify(self.archives.private_path(part.path, upload_part=True).lstat())
            except FileNotFoundError:
                del self.sessions[upload_id]
                return None
        return part

    def upload_session(self, upload_id):
        part = self._get(upload_id)
        if part is not None:
            # The public DTO must not give callers control of the publish path.
            return dict(name=part.name, path=part.path, declared=part.declared, received=part.received)

    async def append_upload_chunk(self, upload_id, offset, stream):
        part = self._get(upload_id)
        if part is None:
            return -1, _MISSING
        chunk = bytearray()
        async for piece in stream:
            self.archives.check()
            if memoryview(piece).nbytes > self.chunk_size - len(chunk):
                return part.received, "分块超过大小上限"
            chunk += piece
        if self._get(upload_id) is not part:
            return -1, _MISSING
        if not self.lock.acquire(blocking=False):
            return part.received, "另一个分块正在写入"
        try:
            if offset != part.received:
                return part.received, "" if offset + len(chunk) == part.received else "分块偏移不连续"
            if part.received + len(chunk) > part.declared:
                return part.received, "超过声明的文件大小"
            # Keep the bounded write and progress update together on the owning
            # thread. A cancelled task must not leave a detached append running.
            await asyncio.sleep(0)
            if self._get(upload_id) is not part:
                return -1, _MISSING
            with part.path.open("r+b", buffering=0) as handle:
                part.verify(os.fstat(handle.fileno()))
                handle.seek(part.received)
                try:
                    if handle.write(chunk) != len(chunk):
                        raise OSError("short upload write")
                except OSError:
                    handle.truncate(part.received)
                    raise
                part.received += len(chunk)
            return part.received, ""
        finally:
            self.lock.release()

    def complete_upload(self, upload_id):
        from gsuid_core.utils.backup.dir_stats import clear_dir_stats_cache
        from gsuid_core.utils.path_safety import is_safe_filename

        part = self._get(upload_id)
        if part is None:
            return "", _MISSING
        if not self.lock.acquire(blocking=False):
            return "", "分块正在写入，请稍后重试"
        try:
            if part.received != part.declared:
                return "", "文件未收完"
            with part.path.open("rb") as handle:
                part.verify(os.fstat(handle.fileno()))
                valid = handle.read(16) != b"SQLite format 3\x00" and zipfile.is_zipfile(handle)
            if not valid:
                part.path.unlink()
                return "", "文件不是合法 zip"
            stem = Path(part.name).stem
            prefix = f"upload-{stem if is_safe_filename(stem) else 'backup'}-{date.today()}"
            index = 1
            while True:
                name = f"{prefix}.zip" if index == 1 else f"{prefix}-{index}.zip"
                target = self.archives._path(self.archives.directory / name, archive=True)
                if not target.exists():
                    break
                index += 1
            os.replace(part.path, target)
            return target.name, ""
        finally:
            self.lock.release()
            del self.sessions[upload_id]
            clear_dir_stats_cache()
