"""Private staging, bounded ZIP reads and managed destinations for persona bundles."""

from io import BytesIO
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZipFile

from plugin_ai import meme_files
from plugin_ai.persona import checked, directory, store
from plugin_settings import _check_write
from port_errors import Unsupported

_MAX_FILES = 2048
_MAX_BYTES = 64 * 1024 * 1024


def repos():
    return meme_files.folder("persona_repos").path


def _staging(path, *, write=False):
    scope = meme_files.folder("persona_repos", write=write)
    path = scope.checked(path)
    if path == scope.path or (path.exists() and not path.is_dir()):
        raise Unsupported("expected a private persona staging directory")
    return scope, path


def inspect_tree(root, *, write=False):
    scope, root = _staging(root, write=write)
    pending = [root]
    count = size = 0
    while pending:
        for item in pending.pop().iterdir():
            scope.checked(item)
            count += 1
            if item.is_dir():
                pending.append(item)
            else:
                size += item.stat().st_size
            if count > _MAX_FILES or size > _MAX_BYTES:
                raise Unsupported("persona bundle exceeds the import budget")
    return root


def _save(scope, path, data):
    _check_write()
    path = scope.checked(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
    try:
        pending.write_bytes(data)
        os.replace(pending, scope.checked(path))
    finally:
        pending.unlink(missing_ok=True)


def extract(data, dest):
    from gsuid_core.utils.zip_safe import _validate_member, UnsafeArchiveError

    scope, dest = _staging(dest, write=True)
    if not isinstance(data, bytes) or len(data) > _MAX_BYTES:
        raise Unsupported("expected bounded persona ZIP bytes")
    if dest.exists() and any(dest.iterdir()):
        raise Unsupported("extract into a new private directory")
    with ZipFile(BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > _MAX_FILES or sum(item.file_size for item in entries) > _MAX_BYTES:
            raise UnsafeArchiveError("oversized persona archive")
        payload = {}
        seen = set()
        total = 0
        for info in entries:
            path = _validate_member(info, dest, skip_dirs=frozenset(), skip_files=frozenset())
            if path is None:
                continue
            scope.checked(path)
            key = str(path).casefold()
            if key in seen:
                raise UnsafeArchiveError("duplicate persona archive path")
            seen.add(key)
            if info.is_dir():
                payload[path] = None
                continue
            with archive.open(info) as stream:
                value = stream.read(_MAX_BYTES - total + 1)
            total += len(value)
            if len(value) != info.file_size or total > _MAX_BYTES:
                raise UnsafeArchiveError("invalid persona archive size")
            payload[path] = value
        # Check the complete archive, including CRC and file/directory
        # conflicts, before publishing any of its contents.
        files = {str(p).casefold() for p, v in payload.items() if v is not None}
        if any(str(parent).casefold() in files for p in payload for parent in p.parents):
            raise UnsafeArchiveError("conflicting persona archive paths")
        dest.mkdir(parents=True, exist_ok=True)
        for path, data in payload.items():
            if data is None:
                path.mkdir(parents=True, exist_ok=True)
            else:
                _save(scope, path, data)


def put_image(path, data):
    scope = meme_files.folder(write=True)
    meme_files.check_size(data)
    _save(scope, meme_files.checked_file(scope, path), data)


def put_profile(path, data):
    store(path, data)


def exported(persona_name, path):
    if path.parent == directory(persona_name):
        return checked(path)
    scope = meme_files.folder()
    return meme_files.checked_file(scope, path)


def export_file(archive, name, path, member):
    path = exported(name, path)
    if len(archive.filelist) >= _MAX_FILES or archive.fp.tell() + path.stat().st_size > _MAX_BYTES:
        raise Unsupported("persona bundle exceeds the export budget")
    archive.write(path, member)
