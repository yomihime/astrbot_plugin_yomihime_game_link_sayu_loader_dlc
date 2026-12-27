"""Assemble the common worker implementation and verified GsCore assets."""

import hashlib
from pathlib import Path

from sayu_build.ai.package import verified_ai
from sayu_build.backup import verified_backup
from sayu_build.cookie_input import verified_account_api, verified_cookie_input
from current_reference import COMMIT, REFERENCE
from sayu_build.image import verified_assets
from sayu_build.imports import add_imports
from sayu_build.media import verified_media
from sayu_build.registry import verified_registry
from sayu_build.runtime_views import verified_runtime_views
from sayu_build.help import verified_help
from sayu_build.html import verified_html
from sayu_build.history import verified_history
from sayu_build.lifecycle import verified_lifecycle
from sayu_build.hakush import verified_public_apis
from sayu_build.locale import verified_locales
from sayu_build.orm import verified_orm_models
from sayu_build.plugin_local import verified_plugin_local
from sayu_build.mys_schema import MODEL_DIR, schema_files
from sayu_build.sign import verified_sign, verified_source
from sayu_build.scheduler import verified_scheduler
from sayu_build.storage import verified_day_store


ROOT = Path(__file__).resolve().parents[2]
MYS_API_PATH = "plugin_mys_schema/api.py"
MYS_API_SHA256 = "b6f646873c79ba4987b8e9fba4ef6ae4be7310e194a67c1beb7e6e6ec99a85cc"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def worker_files(reference):
    worker = ROOT / "worker"
    files = {
        path.relative_to(worker).as_posix(): path.read_bytes()
        for path in worker.rglob("*.py")
        if not path.is_relative_to(MODEL_DIR)
    }
    # The public endpoint table is part of the native plugin API. Verify the
    # pinned source and normalize checkout line endings before sealing the pyz.
    endpoint_source = files[MYS_API_PATH].replace(b"\r\n", b"\n")
    if digest(endpoint_source) != MYS_API_SHA256:
        raise ValueError("pinned native endpoint declarations differ")
    files[MYS_API_PATH] = endpoint_source
    for name, raw in schema_files(MODEL_DIR).items():
        files["plugin_mys_schema/models/" + name] = raw
    # Only pinned declarative defaults are executed when publishing the built-in
    # config objects. Normalize checkout line endings as for the endpoint table.
    templates = sorted(
        name for name in files if name.startswith("plugin_setting_templates/")
    )
    for name in templates:
        files[name] = files[name].replace(b"\r\n", b"\n")
    template_identity = b"".join(
        name.split("/")[-1].encode() + b"\0" + files[name] for name in templates
    )
    if (
        digest(template_identity)
        != "ad91a6e5fd61ed9ce0104490f9636699fa3710537002b14d6e1b1eb594d24bc9"
    ):
        raise ValueError("pinned plugin setting declarations differ")
    files["media_sources.py"] = (
        ROOT / "packages/sayu_loader/sayu/media_sources.py"
    ).read_bytes()
    files["anonymous_sources.py"] = (
        ROOT / "packages/sayu_loader/sayu/anonymous_sources.py"
    ).read_bytes()
    files["player_sources.py"] = (
        ROOT / "packages/sayu_loader/sayu/player_sources.py"
    ).read_bytes()
    files["catalog_sources.py"] = (
        ROOT / "packages/sayu_loader/sayu/catalog_sources.py"
    ).read_bytes()
    files["subject_rules.py"] = (
        ROOT / "packages/sayu_loader/sayu/subject_rules.py"
    ).read_bytes()
    license_path = "licenses/gsuid_core-COPYING.txt"
    files.update(verified_public_apis())
    files.update(verified_plugin_local())
    files["plugin_utils/secret_mask.py"] = verified_source(
        REFERENCE,
        "gsuid_core/utils/secret_mask.py",
        "906a82a22d751ff6d2012aaaeb54a5ea4d643669c19ea2331f3b7982e3f30c4c",
        commit=COMMIT,
    )
    files.update(verified_assets(reference))
    files.update(verified_registry())
    files.update(verified_runtime_views())
    # Keep the original account hints, error code handling and drawing code.
    # Only the path of the immutable image tree changes inside the worker zip.
    error_reply = verified_source(
        REFERENCE,
        "gsuid_core/utils/error_reply.py",
        "403081a8f24dd630669bd48b52152d35d5e1722fa56e7d2502c43f2d5c408160",
        commit=COMMIT,
    )
    files["plugin_utils/error_reply.py"] = (
        b"# Genshin-bots/gsuid_core 88a124ae, GPL-3.0, see licenses/gsuid_core-COPYING.txt\n"
        + error_reply.replace(
            b'TEXT_PATH = Path(__file__).parent / "image" / "texture2d"',
            b"from gsuid_core.utils.image import TEXT_PATH",
        )
    )
    files.update(verified_cookie_input())
    for name, methods in verified_account_api().items():
        files[name] = files.get(name, b"") + b"\n" + methods
    files.update(verified_help(reference))
    files.update(verified_html())
    files.update(verified_media())
    files.update(verified_ai())
    files.update(verified_history())
    files.update(verified_lifecycle())
    files.update(verified_day_store())
    files.update(verified_backup())
    files.update(verified_locales())
    files.update(verified_orm_models(reference))
    files.update(verified_sign())
    files.update(verified_scheduler())
    add_imports(files)
    files[license_path] = (worker / license_path).read_bytes()
    files["__main__.py"] = files.pop("entry.py")
    return files
