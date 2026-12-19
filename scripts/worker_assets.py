"""Assemble the common worker implementation and verified GsCore assets."""

import hashlib
from pathlib import Path

from ai_assets import verified_ai
from backup_assets import verified_backup
from cookie_input_assets import verified_account_api, verified_cookie_input
from image_assets import verified_assets
from media_assets import verified_media
from registry_assets import verified_registry
from help_assets import verified_help
from html_assets import verified_html
from history_assets import verified_history
from lifecycle_assets import verified_lifecycle
from hakush_assets import verified_public_apis
from locale_assets import verified_locales
from orm_assets import verified_orm_models
from plugin_local_assets import verified_plugin_local
from mys_schema_assets import MODEL_DIR, schema_files
from sign_assets import verified_sign, verified_source
from scheduler_assets import verified_scheduler
from storage_assets import verified_day_store


ROOT = Path(__file__).resolve().parents[1]
MYS_API_PATH = "plugin_mys_schema/api.py"
MYS_API_SHA256 = "b6f646873c79ba4987b8e9fba4ef6ae4be7310e194a67c1beb7e6e6ec99a85cc"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def worker_files(reference):
    worker = ROOT / "worker"
    # Historical offline declaration probes are not part of the package runtime.
    probe_modules = {
        "declarations",
        "dependency_data",
        "discovery",
        "public_resources",
        "resource_index",
        "source_assets",
    }
    files = {
        path.relative_to(worker).as_posix(): path.read_bytes()
        for path in worker.rglob("*.py")
        if path.stem not in probe_modules and not path.is_relative_to(MODEL_DIR)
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
        != "d9fd3c18b3d24d19e0db3b39c823ef0689d53ca9bd412a161897a317ad2bb1e3"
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
    license_path = "licenses/gsuid_core-COPYING.txt"
    files.update(verified_public_apis())
    files.update(verified_plugin_local())
    files["plugin_utils/secret_mask.py"] = verified_source(
        reference,
        "gsuid_core/utils/secret_mask.py",
        "c774254ad66bafc4e28a1d0e3989855f28972984c7ccd4df7847631cc9992df2",
    )
    files.update(verified_assets(reference))
    files.update(verified_registry())
    # Keep the original account hints, error code handling and drawing code.
    # Only the path of the immutable image tree changes inside the worker zip.
    error_reply = verified_source(
        reference,
        "gsuid_core/utils/error_reply.py",
        "1eb8afc1aa91f33a1e4f55cfa6976279bca2a220e9406fd1a51cab21eda6b5e1",
    )
    files["plugin_utils/error_reply.py"] = (
        b"# Genshin-bots/gsuid_core 96cd7353, GPL-3.0, see licenses/gsuid_core-COPYING.txt\n"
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
    files.update(verified_locales(reference))
    files.update(verified_orm_models(reference))
    files.update(verified_sign())
    files.update(verified_scheduler())
    files[license_path] = (worker / license_path).read_bytes()
    files["__main__.py"] = files.pop("entry.py")
    return files
