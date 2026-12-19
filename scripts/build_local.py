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

from catalog_assets import catalog_index, public_ids
from environments import selected
from plugin_profiles import local_binding, registry, sample_locks, select_profiles
from snapshot import file_digest, pinned_snapshot, zip_entry
from worker_assets import worker_files


ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / ".sayu-local"
MANIFEST = "packages/sayu_loader/yomihime.manifest.json"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def archive(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as out:
        for name, data in sorted(files.items()):
            info = zip_entry(name)
            out.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
    return stream.getvalue()


def worker_archive(
    lock, *, offline=False, public_resources_only=False, snapshot=None, module=None
):
    if public_resources_only and (offline or snapshot is None):
        raise ValueError(
            "public resource mode needs a pinned snapshot and cannot be offline"
        )
    files = worker_files(LOCAL / "reference")
    if not offline and snapshot is not None and not lock.get("local_plugin"):
        index = catalog_index(snapshot, lock)
        if index is not None:
            files["catalog_index.py"] = index
    policy = {}
    if not lock.get("local_plugin"):
        resources = json.loads((ROOT / "profiles/public_resources.json").read_bytes())
        policy = resources.get(lock["package"], {})
    if module is None:
        # Standalone contract probes can supply a bundled route without a full build.
        modules = json.loads((ROOT / MANIFEST).read_bytes())["modules"]
        module = next(
            (row for row in modules if row["module_id"] == lock.get("module_id")), None
        )
    elif module["module_id"] != lock["module_id"]:
        raise ValueError("worker and manifest module IDs differ")
    owner_writes = tuple(
        cap["capability_id"]
        for cap in (module["capabilities"] if module else ())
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


def prepare(
    key,
    lock,
    *,
    module,
    local,
    data_root=None,
    offline=False,
    public_resources_only=False,
):
    runtime = local / "runtime"
    if lock.get("local_plugin"):
        exe, snapshot, data = local_binding(local, lock)
    else:
        directory = local / key
        requirements = ROOT / "profiles" / f"{key}-requirements.txt"
        exe, _ = selected(directory, requirements.read_bytes())
        snapshot = pinned_snapshot(directory, lock, runtime)
        data = directory / "data"
    blob = worker_archive(
        lock,
        offline=offline,
        public_resources_only=public_resources_only,
        snapshot=snapshot,
        module=module,
    )
    sha = digest(blob)
    target = runtime / f"{key}-{sha}.pyz"
    publish_archive(target, blob)
    if data_root is not None:
        # The salt and profile lock live next to the data directory. Keep
        # sibling routes (e.g. notes and notes.identity) in distinct folders.
        data = data_root / key / "data"
    return (
        str(exe),
        str(target),
        sha,
        str(snapshot),
        lock["snapshot_sha256"],
        str(data),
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


def build(
    *,
    fresh_data=False,
    offline=False,
    public_resources_only=False,
    profiles=(),
    plugins=(),
    local=None,
    target=None,
):
    local = local or LOCAL
    source_manifest = json.loads((ROOT / MANIFEST).read_bytes())
    locks, manifest = select_profiles(
        local, source_manifest, profiles=profiles, plugins=plugins
    )
    if public_resources_only and plugins:
        raise ValueError("local plugins have no pinned public resource policy")
    definitions = registry(locks, manifest)
    data_root = (
        Path(tempfile.mkdtemp(prefix="acceptance-", dir=local)) if fresh_data else None
    )
    workers = {
        key: prepare(
            key,
            spec,
            module=module,
            local=local,
            data_root=data_root,
            offline=offline,
            public_resources_only=public_resources_only,
        )
        for (key, spec), module in zip(locks.items(), manifest["modules"], strict=True)
    }
    payload = assemble_payload(workers, definitions, manifest, locks, offline)
    target = target or ROOT / "dist" / (ROOT_NAME + ".zip")
    publish_archive(target, archive(payload))
    print(target)
    return workers


def assemble_payload(workers, definitions, manifest, locks, offline):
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
    if manifest != json.loads(files[MANIFEST]):
        files[MANIFEST] = json.dumps(manifest, ensure_ascii=False, indent=2).encode()
    files["packages/sayu_loader/sayu/runtime.py"] = (
        "WORKERS = " + pprint.pformat(workers, width=100) + "\n"
        "PLUGINS = " + pprint.pformat(definitions, width=100) + "\n"
    ).encode()
    samples = {
        key: binding
        for key, binding in workers.items()
        if not locks[key].get("local_plugin")
    }
    ids = {}
    for key, binding in samples.items():
        for category, values in public_ids(binding[3], locks[key]).items():
            if category in ids and ids[category] != values:
                raise ValueError("conflicting public ID mappings")
            ids[category] = values
    files["packages/sayu_loader/sayu/public_ids.py"] = (
        "IDS = " + repr(ids) + "\n"
    ).encode("ascii")
    if not offline:
        # The build binds one published catalog vocabulary to the shared SDK
        # adapter. Profiles without a declaration do not contribute an index.
        indexes = {
            index
            for key, binding in samples.items()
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
    return files


ROOT_NAME = "astrbot_plugin_yomihime_game_link_sayu_loader_dlc"
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--fresh-data", action="store_true", help="bind new empty private profiles"
    )
    parser.add_argument(
        "--profile", action="append", choices=sample_locks(), default=[]
    )
    parser.add_argument(
        "--plugin", action="append", default=[], help="prepared local route, repeatable"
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
    if not options.profile and not options.plugin:
        parser.error("select a prepared --plugin or --profile")
    if options.plugin and options.public_resources_only:
        parser.error("local plugins have no pinned public resource policy")
    build(
        profiles=options.profile,
        plugins=options.plugin,
        fresh_data=options.fresh_data,
        offline=options.offline,
        public_resources_only=options.public_resources_only,
    )
