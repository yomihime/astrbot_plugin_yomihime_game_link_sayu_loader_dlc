"""Assemble the common worker implementation and verified GsCore assets."""

from sayu_build.ai.package import verified_ai
from sayu_build.backup import verified_backup
from sayu_build.bundle import worker_sources
from sayu_build.cookie_input import verified_account_api, verified_cookie_input
from sayu_build.hakush import verified_public_apis
from sayu_build.help import verified_help
from sayu_build.history import verified_history
from sayu_build.html import verified_html
from sayu_build.image import verified_assets
from sayu_build.imports import add_imports
from sayu_build.lifecycle import verified_lifecycle
from sayu_build.locale import verified_locales
from sayu_build.media import verified_media
from sayu_build.orm import verified_orm_models
from sayu_build.plugin_local import verified_plugin_local
from sayu_build.reference import COMMIT, REFERENCE, verified_source
from sayu_build.registry import verified_registry
from sayu_build.runtime_views import verified_runtime_views
from sayu_build.scheduler import verified_scheduler
from sayu_build.sign import verified_sign
from sayu_build.storage import verified_day_store


def worker_files():
    files = worker_sources()
    files.update(verified_public_apis())
    files.update(verified_plugin_local())
    files["plugin_utils/secret_mask.py"] = verified_source(
        REFERENCE,
        "gsuid_core/utils/secret_mask.py",
        "906a82a22d751ff6d2012aaaeb54a5ea4d643669c19ea2331f3b7982e3f30c4c",
    )
    files.update(verified_assets())
    files.update(verified_registry())
    files.update(verified_runtime_views())
    # Keep the original account hints, error code handling and drawing code.
    # Only the path of the immutable image tree changes inside the worker zip.
    error_reply = verified_source(
        REFERENCE,
        "gsuid_core/utils/error_reply.py",
        "403081a8f24dd630669bd48b52152d35d5e1722fa56e7d2502c43f2d5c408160",
    )
    files["plugin_utils/error_reply.py"] = (
        f"# Genshin-bots/gsuid_core {COMMIT[:8]}, GPL-3.0, see licenses/gsuid_core-COPYING.txt\n".encode()
        + error_reply.replace(
            b'TEXT_PATH = Path(__file__).parent / "image" / "texture2d"',
            b"from gsuid_core.utils.image import TEXT_PATH",
        )
    )
    files.update(verified_cookie_input())
    for name, methods in verified_account_api().items():
        files[name] = files.get(name, b"") + b"\n" + methods
    files.update(verified_help())
    files.update(verified_html())
    files.update(verified_media())
    files.update(verified_ai())
    files.update(verified_history())
    files.update(verified_lifecycle())
    files.update(verified_day_store())
    files.update(verified_backup())
    files.update(verified_locales())
    files.update(verified_orm_models())
    files.update(verified_sign())
    files.update(verified_scheduler())
    add_imports(files)
    files["__main__.py"] = files.pop("entry.py")
    return files
