"""Journal paths, caches and locks for one AI generation, partitioned by owner."""

from functools import wraps
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from types import SimpleNamespace

from plugin_ai.files import PrivateFolder
from plugin_ai.store import owner
from port_errors import Unsupported


def authorize_migration():
    from plugin_ai.catalog import require_management

    require_management()
    owner(write=True)


def journal_scope(root, check):
    states = {}
    root = Path(root).absolute()

    def current(*, write=False):
        check()
        grant = owner(write=write)
        key = grant.adapter, grant.actor
        if key not in states:
            folder = PrivateFolder(root, "journals", grant)
            states[key] = SimpleNamespace(
                JOURNAL_DIR=folder.path, folder=folder, watermark_ts=0.0, legacy_owner="",
                _SHARD_CACHE={}, _SHARD_LOCKS={},
                _SHARD_UPDATE_TS={}, _RECENT_ENTRY_TS={},
            )
        return states[key]

    def checked(path, *, write=False):
        return current(write=write).folder.checked(path)

    def mkdir(path, **options):
        if not checked(path).is_dir():
            checked(path, write=True).mkdir(**options)

    def archives(path, *, write=False):
        folder = checked(path, write=write)
        if (folder.name != "archives" or folder.parent.parent != current().JOURNAL_DIR / "personas"
                or folder.exists() and not folder.is_dir()):
            raise Unsupported("expected an owner-specific persona archive directory")
        return folder

    def save(path, text, *, encoding):
        path = checked(path, write=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            pending = Path(stream.name)
        try:
            count = pending.write_text(text, encoding=encoding)
            os.replace(pending, checked(path, write=True))
            return count
        finally:
            pending.unlink(missing_ok=True)

    def local(function):
        # The binding is tied to the caller's task. Keep native shard locks
        # and execute the short file operation there, never in a borrowed task.
        @wraps(function)
        async def scoped(*args, **kwargs):
            current()
            return function(*args, **kwargs)
        return scoped

    return SimpleNamespace(current=current, checked=checked, archives=archives, mkdir=mkdir, save=save,
                           local=local, clear=states.clear)
