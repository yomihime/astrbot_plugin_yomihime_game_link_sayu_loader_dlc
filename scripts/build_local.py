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

from sayu_build.catalog import catalog_index, public_ids
from environments import selected
from plugin_profiles import (
    enable_account_apis,
    enable_local_ai_tools,
    enable_mcp_vaults,
    enable_notifications,
    local_binding,
    registry,
    sample_locks,
    select_profiles,
)
from snapshot import file_digest, pinned_snapshot, zip_entry
from sayu_build.worker import worker_files
from service_reads import declare_service_reads
from worker_policy import upload_policy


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


def process_candidates(snapshot):
    """Index possible process-pool imports without executing or parsing plugin code."""
    if snapshot is None:
        # A standalone test worker has no bound source until it starts.
        return None
    with zipfile.ZipFile(snapshot) as bundle:
        return tuple(sorted({
            member.filename.rsplit("/", 1)[-1] for member in bundle.infolist()
            if member.filename.endswith(".py") and member.file_size <= 256 * 1024
            and b"to_process" in bundle.read(member)
        }))


def worker_archive(
    lock, *, offline=False, public_resources_only=False, snapshot=None, module=None,
    upload_grants=(),
):
    if upload_grants and (offline or public_resources_only):
        raise ValueError("upload permissions require an online worker")
    local_ai_tools = lock.get("local_ai_tools") is True
    if local_ai_tools and not (offline and lock.get("local_plugin")):
        raise ValueError("local AI tools require an offline local plugin")
    if public_resources_only and (offline or snapshot is None):
        raise ValueError(
            "public resource mode needs a pinned snapshot and cannot be offline"
        )
    files = worker_files(LOCAL / "reference")
    if local_ai_tools:
        from sayu_build.ai.trigger import enable_tool_schemas

        enable_tool_schemas(files)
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
    elif snapshot is not None:
        # Directory declarations also drive validation and cache layout
        # without a broker. This never enables a network transport.
        from resource_policy import from_snapshot

        _, directories = from_snapshot(snapshot, lock, directories_only=True)
    frozen_indexes = {
        key: tuple(sorted(urls)) for key, urls in sorted(platform_indexes.items())
    }
    writeback = None
    if not lock.get("local_plugin") and lock.get("role_session_writeback"):
        spec = lock["role_session_writeback"]
        if spec["plugin"] != lock["package"] or "account_remote" not in owner_writes:
            raise ValueError("role session writeback needs a matching private form profile")
        writeback = dict(spec, partition=tuple(spec["partition"]))
    vault = lock.get("mcp_vault") is True
    if vault and (not lock.get("local_plugin") or "account" not in owner_writes):
        raise ValueError("MCP vault requires a private local account operation")
    files["game_profile.py"] = (
        f"PACKAGE = {lock['package']!r}\nPREFIX = {lock['prefix']!r}\n"
        f"RUNTIME_MODE = {lock.get('runtime_mode', 'package')!r}\n"
        f"OFFLINE = {offline!r}\n"
        f"MODULE_ROUTE = {lock.get('module_id', '')!r}\n"
        f"PLAYER_POLICIES = {lock.get('player_policies', ())!r}\n"
        f"ROLE_SESSION_WRITEBACK = {writeback!r}\n"
        f"AMBR_ASSETS = {policy.get('ambr_assets') is True!r}\n"
        f"OWNER_WRITES = {tuple(name for name in owner_writes if name != 'notify')!r}\n"
        f"NOTIFICATIONS = {'notify' in owner_writes!r}\n"
        f"MCP_VAULT = {vault!r}\n"
        f"LOCAL_AI_TOOLS = {local_ai_tools!r}\n"
        f"PROCESS_CANDIDATES = {process_candidates(snapshot)!r}\n"
        f"SERVICE_EXPORTS = {lock.get('service_exports', {})!r}\n"
        f"UPLOAD_GRANTS = {tuple(upload_grants)!r}\n"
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
    upload_grants=(),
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
        upload_grants=upload_grants,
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
    upload_policy_path=None,
    notifications=(),
    account_apis=(),
    mcp_vaults=(),
    local_ai_tools=(),
    read_services=(),
):
    local = local or LOCAL
    source_manifest = json.loads((ROOT / MANIFEST).read_bytes())
    locks, manifest = select_profiles(
        local, source_manifest, profiles=profiles, plugins=plugins
    )
    if public_resources_only and plugins:
        raise ValueError("local plugins have no pinned public resource policy")
    enable_account_apis(locks, manifest, source_manifest, account_apis)
    enable_mcp_vaults(locks, manifest, mcp_vaults)
    enable_local_ai_tools(locks, local_ai_tools, offline=offline)
    enable_notifications(manifest, notifications)
    reads = declare_service_reads(locks, manifest, read_services)
    definitions = registry(locks, manifest)
    uploads = upload_policy(
        upload_policy_path, manifest["module_order"],
        offline=offline, public_resources_only=public_resources_only,
    )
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
            upload_grants=uploads.get(module["module_id"], ()),
        )
        for (key, spec), module in zip(locks.items(), manifest["modules"], strict=True)
    }
    payload = assemble_payload(workers, definitions, manifest, locks, offline, service_reads=reads)
    target = target or ROOT / "dist" / (ROOT_NAME + ".zip")
    publish_archive(target, archive(payload))
    print(target)
    return workers


def assemble_payload(workers, definitions, manifest, locks, offline, *, service_reads=None):
    files = {
        name: (ROOT / name).read_bytes()
        for name in (
            "LICENSE",
            "__init__.py",
            "logo.png",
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
    player_policies = {
        key: spec["player_policies"] for key, spec in locks.items() if spec.get("player_policies")
    }
    files["packages/sayu_loader/sayu/runtime.py"] = (
        "WORKERS = " + pprint.pformat(workers, width=100) + "\n"
        "PLUGINS = " + pprint.pformat(definitions, width=100) + "\n"
        "PLAYER_POLICIES = " + pprint.pformat(player_policies, width=100) + "\n"
        "SERVICE_READS = " + pprint.pformat(service_reads or {}, width=100) + "\n"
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
    parser.add_argument(
        "--read-service", action="append", default=[], metavar="CALLER=PROVIDER:PLUGIN:SERVICE",
        help="allow one private direct command to read a named SDK service on another local route",
    )
    parser.add_argument(
        "--account-api", action="append", default=[], metavar="MODULE_ID=FAMILY",
        help="declare private hk4e or hkrpg issuer APIs for a local --account plugin (repeatable)",
    )
    parser.add_argument(
        "--local-ai-tools", action="append", default=[], metavar="MODULE_ID",
        help="enable local AI tool declarations on an offline plugin, without model access",
    )
    parser.add_argument(
        "--mcp-vault", action="append", default=[], metavar="MODULE_ID",
        help="allow private MCP credentials with a separately provisioned OS vault entry",
    )
    parser.add_argument(
        "--notifications", action="append", default=[], metavar="MODULE_ID",
        help="enable revocable, per-conversation notification consent commands",
    )
    parser.add_argument(
        "--upload-policy", type=Path,
        help="private JSON file of allowed upload destinations by module ID",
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
        upload_policy_path=options.upload_policy,
        notifications=options.notifications,
        mcp_vaults=options.mcp_vault,
        local_ai_tools=options.local_ai_tools,
        read_services=options.read_service,
        account_apis=options.account_api,
    )
