"""Build a localhost-only YGL candidate and byte-pinned private workers."""

import argparse
import hashlib
import io
import json
import os
import pprint
import tempfile
import zipfile
from pathlib import Path

from ai_assets import verified_ai
from catalog_assets import catalog_index, public_ids
from environments import selected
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
from mys_schema_assets import MODEL_DIR, schema_files
from snapshot import file_digest, pinned_snapshot, zip_entry
from sign_assets import verified_sign, verified_source
from scheduler_assets import verified_scheduler


ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / ".sayu-local"
MYS_API_PATH = "plugin_mys_schema/api.py"
MYS_API_SHA256 = "b6f646873c79ba4987b8e9fba4ef6ae4be7310e194a67c1beb7e6e6ec99a85cc"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def archive(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as out:
        for name, data in sorted(files.items()):
            info = zip_entry(name)
            out.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
    return stream.getvalue()


def worker_archive(lock, *, offline=False, public_resources_only=False, snapshot=None):
    if public_resources_only and (offline or snapshot is None):
        raise ValueError(
            "public resource mode needs a pinned snapshot and cannot be offline"
        )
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
    templates = sorted(name for name in files if name.startswith("plugin_setting_templates/"))
    for name in templates:
        files[name] = files[name].replace(b"\r\n", b"\n")
    template_identity = b"".join(
        name.split("/")[-1].encode() + b"\0" + files[name] for name in templates
    )
    if digest(template_identity) != "d9fd3c18b3d24d19e0db3b39c823ef0689d53ca9bd412a161897a317ad2bb1e3":
        raise ValueError("pinned plugin setting declarations differ")
    files["media_sources.py"] = (ROOT / "packages/sayu_loader/sayu/media_sources.py").read_bytes()
    files["anonymous_sources.py"] = (
        ROOT / "packages/sayu_loader/sayu/anonymous_sources.py"
    ).read_bytes()
    files["player_sources.py"] = (
        ROOT / "packages/sayu_loader/sayu/player_sources.py"
    ).read_bytes()
    files["catalog_sources.py"] = (ROOT / "packages/sayu_loader/sayu/catalog_sources.py").read_bytes()
    if not offline and snapshot is not None:
        index = catalog_index(snapshot, lock)
        if index is not None:
            files["catalog_index.py"] = index
    license_path = "licenses/gsuid_core-COPYING.txt"
    files.update(verified_public_apis())
    files["plugin_utils/secret_mask.py"] = verified_source(
        LOCAL / "reference",
        "gsuid_core/utils/secret_mask.py",
        "c774254ad66bafc4e28a1d0e3989855f28972984c7ccd4df7847631cc9992df2",
    )
    files.update(verified_assets(LOCAL / "reference"))
    files.update(verified_registry())
    # Keep the original account hints, error code handling and drawing code.
    # Only the path of the immutable image tree changes inside the worker zip.
    error_reply = verified_source(
        LOCAL / "reference", "gsuid_core/utils/error_reply.py",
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
    files.update(verified_help(LOCAL / "reference"))
    files.update(verified_html())
    files.update(verified_media())
    files.update(verified_ai())
    files.update(verified_history())
    files.update(verified_lifecycle())
    files.update(verified_locales(LOCAL / "reference"))
    files.update(verified_orm_models(LOCAL / "reference"))
    files.update(verified_sign())
    files.update(verified_scheduler(LOCAL / "reference"))
    files[license_path] = (worker / license_path).read_bytes()
    files["__main__.py"] = files.pop("entry.py")
    resources = json.loads((ROOT / "profiles/public_resources.json").read_bytes())
    policy = resources.get(lock["package"], {})
    manifest = json.loads(
        (ROOT / "packages/sayu_loader/yomihime.manifest.json").read_bytes()
    )
    owner_writes = tuple(
        cap["capability_id"]
        for module in manifest["modules"]
        if module["module_id"] == lock.get("module_id")
        for cap in module["capabilities"]
        if cap["effect"] == "write" and cap["privacy_floor"] == "owner"
    )
    static_urls, directories, stream_objects = (), (), ()
    platform_indexes = {}
    pinned_images = {}
    if public_resources_only:
        from resource_policy import from_snapshot, published_images

        pinned_images = published_images(snapshot, lock, policy, ROOT / "profiles")
        stream_objects = []
        static_urls, directories = from_snapshot(
            snapshot,
            lock,
            stream_objects=stream_objects,
            platform_indexes=platform_indexes,
            policy=policy,
        )
    frozen_indexes = {
        key: tuple(sorted(urls)) for key, urls in sorted(platform_indexes.items())
    }
    files["game_profile.py"] = (
        f"PACKAGE = {lock['package']!r}\nPREFIX = {lock['prefix']!r}\n"
        f"RUNTIME_MODE = {lock.get('runtime_mode', 'package')!r}\n"
        f"OFFLINE = {offline!r}\n"
        f"MODULE_ROUTE = {lock.get('module_id', '')!r}\n"
        f"OWNER_WRITES = {owner_writes!r}\n"
        f"PUBLIC_RESOURCES_ONLY = {public_resources_only!r}\n"
        f"STATIC_RESOURCE_URLS = {tuple(static_urls)!r}\n"
        f"PUBLISHED_IMAGE_DIGESTS = {pinned_images!r}\n"
        f"STATIC_STREAM_OBJECTS = {tuple(sorted(stream_objects))!r}\n"
        f"STATIC_RESOURCE_DIRECTORIES = {tuple(directories)!r}\n"
        f"STATIC_PLATFORM_INDEXES = {frozen_indexes!r}\n"
        f"SHA256_MANIFEST_DIRECTORY = {policy.get('sha256_manifest_directory')!r}\n"
        f"JSON_COLLECTIONS = {policy.get('json_collections', {})!r}\n"
        f"PUBLIC_IMAGE_ORIGINS = {tuple(policy.get('image_origins', ()))!r}\n"
        f"PUBLIC_BULK_MIRRORS = {tuple(policy.get('bulk_mirrors', ()))!r}\n"
    ).encode("utf-8")
    return archive(files)


def prepare(key, lock, *, data_root=None, offline=False, public_resources_only=False):
    directory = LOCAL / key
    requirements = ROOT / "profiles" / f"{key}-requirements.txt"
    exe, _ = selected(directory, requirements.read_bytes())
    runtime = LOCAL / "runtime"
    snapshot = pinned_snapshot(directory, lock, runtime)
    blob = worker_archive(
        lock,
        offline=offline,
        public_resources_only=public_resources_only,
        snapshot=snapshot,
    )
    sha = digest(blob)
    target = runtime / f"{key}-{sha}.pyz"
    publish_archive(target, blob)
    return (
        str(exe),
        str(target),
        sha,
        str(snapshot),
        lock["snapshot_sha256"],
        str(directory / "data" if data_root is None else data_root / key),
    )


def publish_archive(target, data):
    target.parent.mkdir(exist_ok=True, parents=True)
    if target.exists() and file_digest(target) == digest(data):
        return
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temp:
        pending = Path(temp.name)
    try:
        pending.write_bytes(data)
        os.replace(pending, target)
    finally:
        pending.unlink(missing_ok=True)


def build(*, fresh_data=False, offline=False, public_resources_only=False):
    locks = json.loads((ROOT / "profiles/lock.json").read_bytes())
    data_root = (
        Path(tempfile.mkdtemp(prefix="acceptance-", dir=LOCAL)) if fresh_data else None
    )
    workers = {
        key: prepare(
            key,
            spec,
            data_root=data_root,
            offline=offline,
            public_resources_only=public_resources_only,
        )
        for key, spec in locks.items()
    }
    files = {
        name: (ROOT / name).read_bytes()
        for name in (
            "LICENSE",
            "__init__.py",
            "main.py",
            "metadata.yaml",
            "ygl-plugin.json",
        )
    }
    package = ROOT / "packages/sayu_loader"
    for file in package.rglob("*"):
        if file.suffix in {".json", ".py"}:
            files[file.relative_to(ROOT).as_posix()] = file.read_bytes()
    files["packages/sayu_loader/sayu/runtime.py"] = (
        "WORKERS = " + pprint.pformat(workers, width=100) + "\n"
    ).encode()
    ids = {}
    for key, binding in workers.items():
        for category, values in public_ids(binding[3], locks[key]).items():
            if category in ids and ids[category] != values:
                raise ValueError("conflicting public ID mappings")
            ids[category] = values
    files["packages/sayu_loader/sayu/public_ids.py"] = ("IDS = " + repr(ids) + "\n").encode("ascii")
    if not offline:
        # The build binds one published catalog vocabulary to the shared SDK
        # adapter. Profiles without a declaration do not contribute an index.
        indexes = {
            index for key, binding in workers.items()
            if (index := catalog_index(binding[3], locks[key])) is not None
        }
        if len(indexes) > 1:
            raise ValueError("conflicting public catalog vocabularies")
        if indexes:
            files["packages/sayu_loader/sayu/catalog_index.py"] = indexes.pop()
    rows = [
        {"path": name, "size": len(data), "sha256": digest(data)}
        for name, data in sorted(files.items())
    ]
    inventory = b"".join(
        f"{row['path']}\0{row['size']}\0{row['sha256']}\n".encode() for row in rows
    )
    manifest = json.loads(files["packages/sayu_loader/yomihime.manifest.json"])
    files["release.json"] = json.dumps(
        {
            "schema": "ygl.release/2",
            "plugin_id": {"author": manifest["author"], "name": ROOT_NAME},
            "package_id": manifest["package_id"],
            "release": manifest["release"],
            "payload_digest": digest(inventory),
            "files": rows,
        },
        indent=2,
    ).encode()
    target = ROOT / "dist" / (ROOT_NAME + ".zip")
    target.parent.mkdir(exist_ok=True)
    publish_archive(target, archive(files))
    print(target)
    return workers


ROOT_NAME = "astrbot_plugin_yomihime_game_link_sayu_loader_dlc"
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--fresh-data", action="store_true", help="bind new empty private profiles"
    )
    network = parser.add_mutually_exclusive_group()
    network.add_argument(
        "--offline",
        action="store_true",
        help="run upstream code with external networking disabled",
    )
    network.add_argument(
        "--public-resources-only",
        action="store_true",
        help="allow only the pinned static resource GET port; block direct upstream networking",
    )
    options = parser.parse_args()
    build(
        fresh_data=options.fresh_data,
        offline=options.offline,
        public_resources_only=options.public_resources_only,
    )
