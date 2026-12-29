"""Private persona paths and atomic writes for plugin-managed characters."""

import os
from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile

from plugin_settings import _check_write
from port_errors import Unsupported


def _plain(path, *, directory=False):
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise Unsupported("persona paths cannot be links")
    if path.exists():
        if directory and not path.is_dir():
            raise Unsupported("expected a private persona directory")
        if not directory and (not path.is_file() or path.stat().st_nlink != 1):
            raise Unsupported("expected a private persona file")
    return path


def _name(name):
    from gsuid_core.utils.path_safety import is_safe_filename

    if (not isinstance(name, str) or not name or not is_safe_filename(name) or name.endswith((".", " "))
            or any(c in name for c in "/\\:\0") or PureWindowsPath(name).is_reserved()):
        raise ValueError("expected a single persona name")
    return name


def private_root():
    from gsuid_core.ai_core.resource import PERSONA_PATH
    from gsuid_core.data_store import AI_CORE_PATH

    if PERSONA_PATH != AI_CORE_PATH / "persona" or AI_CORE_PATH.resolve() != AI_CORE_PATH.absolute():
        raise Unsupported("persona root outside the plugin profile")
    return _plain(PERSONA_PATH, directory=True)


def directory(name):
    return _plain(private_root() / _name(name), directory=True)


def portrait_directory(name, stems, extensions, references):
    if not name.strip():
        return None
    try:
        root = directory(name)
    except ValueError:
        return None
    for stem in stems:
        for ext in extensions:
            checked(root / (stem + ext))
    folder = _plain(root / _name(references), directory=True)
    if folder.is_dir():
        for item in folder.iterdir():
            if item.suffix.lower() in extensions:
                _name(item.name)
                _plain(item)
    return root


def persona_files(root):
    for item in root.iterdir():
        if item.is_symlink() or getattr(item, "is_junction", lambda: False)():
            raise Unsupported("persona paths cannot be links")
        if item.is_dir():
            yield from persona_files(item)
        else:
            yield _plain(item)


def checked(path):
    path = Path(path)
    if path.parent != directory(path.parent.name):
        raise Unsupported("persona path outside the private character directory")
    _name(path.name)
    return _plain(path)


def existing(name):
    if name and name != "智能助手" and not checked(directory(name) / "persona.md").is_file():
        raise Unsupported("unknown private persona")


def store(path, data):
    _check_write()
    path = checked(path)
    path.parent.mkdir(exist_ok=True)
    # The profile is shared across generations. Never truncate an inode
    # handed in by a plugin, even when replacing an existing picture.
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
    try:
        pending.write_bytes(data)
        os.replace(pending, checked(path))
    finally:
        pending.unlink(missing_ok=True)


def profile_files(name):
    from gsuid_core.ai_core.persona.models import SUPPORTED_AUDIO_FORMATS

    folder = directory(name)
    allowed = {"avatar.png", "image.png", "persona.md", "persona.json", "config.json", "appearance.txt",
               "voice_anchor.txt"}
    allowed.update("audio" + ext for ext in SUPPORTED_AUDIO_FORMATS)
    children = list(folder.iterdir())
    if any(item.name not in allowed for item in children):
        raise Unsupported("persona has unmanaged content")
    for item in children:
        checked(item)
    return children


def delete_profile(name):
    _check_write()
    folder = directory(name)
    if not folder.exists():
        return False
    children = profile_files(name)
    for item in children:
        checked(item).unlink()
    folder.rmdir()
    return True
