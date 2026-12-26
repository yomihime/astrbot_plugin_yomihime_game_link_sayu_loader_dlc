"""Managed persona copies, voice upgrades and prompt group files."""

from contextlib import contextmanager
from io import StringIO
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from plugin_ai.persona import _name, _plain, checked, delete_profile, directory, profile_files, store
from plugin_ai.store import owner
from plugin_settings import _check_write
from port_errors import Unsupported


def manage(name):
    _check_write()
    owner(write=True)
    if directory(name).exists():
        profile_files(name)


def copy_profile(source, destination, manager, empty_deployment):
    manage(source)
    files = profile_files(source)
    folder = directory(destination)
    folder.mkdir(exist_ok=False)
    try:
        for item in files:
            store(folder / item.name, checked(item).read_bytes())
        # Do not yield to another command while the duplicate still has the
        # original role's live channels, even if copying its pack binds fails.
        if not manager.restore_channel_deployment(destination, empty_deployment):
            raise Unsupported("cannot reset channels on the copied persona")
    except BaseException:
        manager.drop_cache(destination)
        delete_profile(destination)
        raise


@contextmanager
def voice_file(path, mode, *, encoding):
    if mode == "r":
        with checked(path).open("r", encoding=encoding) as stream:
            yield stream
    elif mode == "w":
        _check_write()
        with StringIO() as stream:
            yield stream
            store(path, stream.getvalue().encode(encoding))
    else:
        raise Unsupported("invalid persona file mode")


def prompt_root():
    from gsuid_core.ai_core.resource import PROMPT_GROUP_PATH
    from gsuid_core.data_store import AI_CORE_PATH

    if PROMPT_GROUP_PATH != AI_CORE_PATH / "prompt_groups" or AI_CORE_PATH.resolve() != AI_CORE_PATH.absolute():
        raise Unsupported("prompt groups require a private plugin profile")
    return _plain(PROMPT_GROUP_PATH, directory=True)


def prompt_path(name):
    folder = _plain(prompt_root() / _name(name), directory=True)
    return _plain(folder / "prompts.json")


def write_prompt(path, text):
    _check_write()
    path = Path(path)
    if path != prompt_path(path.parent.name):
        raise Unsupported("unknown prompt file")
    path.parent.mkdir(exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
    try:
        pending.write_text(text, encoding="utf-8")
        os.replace(pending, prompt_path(path.parent.name))
    finally:
        pending.unlink(missing_ok=True)
