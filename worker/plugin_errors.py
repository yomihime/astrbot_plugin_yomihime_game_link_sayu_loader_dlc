"""Materialize the verified native texture directory for this generation."""

from importlib import import_module
from pathlib import Path
import pkgutil
import sys
from tempfile import TemporaryDirectory


def _materialize(directory, names):
    directory.mkdir()
    for name in names:
        raw = pkgutil.get_data(__name__, "plugin_image_assets/" + name)
        if raw is None:
            raise ImportError("missing verified native texture")
        (directory / name).write_bytes(raw)
    return directory


def install_errors(data):
    from gsuid_core.utils import image
    from plugin_texture_names import CARD_TEXTURES, TEXTURES

    Path(data).mkdir(parents=True, exist_ok=True)
    directory = TemporaryDirectory(dir=data, prefix="error-assets-")
    try:
        root = Path(directory.name)
        image.TEXT_PATH = _materialize(root / "texture2d", TEXTURES)
        image.image_tools.TEXT_PATH = image.TEXT_PATH
        image.image_tools.BG_PATH = _materialize(root / "default_bg", ("bg.jpg",))
        image.ACCOUNT_TEXTURE_PATH = _materialize(root / "account", CARD_TEXTURES)
        image.COOKIE_TEXTURE_PATH = _materialize(root / "pic", ("ck_fg.png",))
        sys.modules.pop("gsuid_core.utils.error_reply", None)
        import_module("gsuid_core.utils.error_reply")
        return directory
    except BaseException:
        directory.cleanup()
        raise
