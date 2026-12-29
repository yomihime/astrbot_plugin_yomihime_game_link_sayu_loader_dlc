"""Render the gsuid_core QR payload for each adapter using private plugin storage."""

import base64
from io import BytesIO
import os
from pathlib import Path, PureWindowsPath
import sys
import tempfile

from plugin_data_store import storage_lifetime
from port_errors import Unsupported


def install_qrlogin(package, data_root):
    root = Path(data_root).resolve()
    check = storage_lifetime()

    def output_path(path):
        check()
        destination = Path(path).absolute()
        if (
            PureWindowsPath(destination).drive.startswith("\\\\")
            or destination == root
            or not destination.is_relative_to(root)
            or destination.resolve() != destination
            or (destination.exists() and (
                not destination.is_file() or destination.stat().st_nlink != 1
            ))
        ):
            raise Unsupported("QR attachment must be written to private plugin data")
        return destination

    async def get_qrcode_base64(url, path, bot_id):
        check()
        import qrcode

        code = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_L,
            box_size=10,
            border=4,
        )
        code.add_data(url)
        code.make(fit=True)
        image = code.make_image(fill_color=(255, 134, 36), back_color="white")
        payload = BytesIO()
        if bot_id == "onebot":
            destination = output_path(path)
            image = image.resize((700, 700))
            image.save(
                payload,
                format="PNG",
                save_all=True,
                append_images=[image],
                duration=100,
                loop=0,
            )
            output_path(destination)
            pending = None
            try:
                with tempfile.NamedTemporaryFile(
                    dir=destination.parent, delete=False
                ) as stream:
                    pending = Path(stream.name)
                    stream.write(payload.getvalue())
                output_path(destination)
                check()
                os.replace(pending, destination)
            finally:
                if pending is not None:
                    pending.unlink(missing_ok=True)
        else:
            image.save(payload, format="PNG")
        raw = payload.getvalue()
        check()
        return (
            "base64://" + base64.b64encode(raw).decode("ascii")
            if bot_id == "onebot_v12"
            else raw
        )

    package(
        "gsuid_core.utils.cookie_manager",
        Path(__file__).parent / "plugin_cookie_manager",
    )
    module = package("gsuid_core.utils.cookie_manager.qrlogin")
    module.get_qrcode_base64 = get_qrcode_base64
    sys.modules.pop("gsuid_core.utils.cookie_manager._native_qr", None)

    async def _legacy_refresh(code_data):
        check()
        from gsuid_core.utils.cookie_manager import _native_qr

        result = await _native_qr._legacy_refresh(code_data)
        check()
        return result

    async def _legacy_qrcode_login(bot, ev, user_id):
        check()
        from gsuid_core.utils.cookie_manager import _native_qr
        from plugin_account_intake import require_account_owner

        require_account_owner(ev.bot_id, user_id)
        if ev.user_type != "direct" or ev.user_id != user_id or bot.ev is not ev:
            raise Unsupported("QR login requires the invoking private owner")
        with tempfile.TemporaryDirectory(dir=root, prefix="qr-") as directory:
            result = await _native_qr._legacy_qrcode_login(
                bot, ev, user_id, path=output_path(Path(directory) / "code.gif")
            )
            check()
            return result

    def resolve(name):
        fallback = {"refresh": _legacy_refresh, "qrcode_login": _legacy_qrcode_login}.get(name)
        if fallback is None:
            raise AttributeError(name)
        check()
        from gsuid_core.utils._mihoyo_compat import resolve_mihoyo_symbol

        return resolve_mihoyo_symbol(module.__name__, name, f"core_mihoyo.api.{name}", lambda: fallback)

    module._legacy_refresh = _legacy_refresh
    module._legacy_qrcode_login = _legacy_qrcode_login
    module.__getattr__ = resolve
