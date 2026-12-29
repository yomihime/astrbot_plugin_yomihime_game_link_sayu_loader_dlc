"""Bind optional, in-memory vector stores to a single worker and delivery partition."""

from contextlib import AsyncExitStack
from pathlib import Path
import re

from port_errors import Unsupported


def _identity():
    from gsuid_core.ai_core import check_active
    from plugin_ai.planning import partition_key

    check_active()
    return partition_key()


def _local_provider():
    from gsuid_core.ai_core import skill_files
    from gsuid_core.ai_core.rag import base, embedding_registry
    from gsuid_core.ai_core.rag.embedding.base import EmbeddingProvider

    candidate = base.embedding_provider
    # Never invoke a factory to infer whether a substituted provider is local.
    # A registered class must identify this plugin and the exact implementation.
    if isinstance(candidate, EmbeddingProvider) and any(
        entry.kind == "local" and entry.plugin == skill_files.plugin and entry.factory is type(candidate)
        for entry in embedding_registry.list_external_providers().values()
    ):
        return candidate
    raise Unsupported("register the current plugin's local embedding provider class first")


def open_store(instance, path):
    from gsuid_core import ai_core
    from plugin_ai.store import owner

    if not isinstance(path, (str, Path)) or str(path) != ":memory:":
        raise Unsupported("only an in-memory vector collection is available")
    owner(write=True)
    identity = _identity()
    provider = _local_provider()
    from qdrant_client import AsyncQdrantClient

    inner = AsyncQdrantClient(location=":memory:")
    instance._inner = inner
    instance._client = inner._client
    vars(ai_core).setdefault("_local_vectors", {})[instance] = (identity, provider, inner)


def checked(instance, *, write=False):
    from gsuid_core import ai_core
    from plugin_ai.store import owner

    owner(write=write)
    stores = vars(ai_core).get("_local_vectors", {})
    record = next((value for key, value in stores.items() if key is instance), None)
    if (not record or record[0] != _identity() or record[1] is not _local_provider()
            or instance._inner is not record[2]):
        raise Unsupported("vector collection is not active for this caller")
    return instance


def client():
    from gsuid_core.ai_core.rag import base

    if base.client is None:
        return None
    return checked(base.client)


def scopes(keys):
    if client() is not None:
        from plugin_ai.timeline import require_scopes

        require_scopes(keys)


def provider():
    from gsuid_core.ai_core.rag import base

    if base.embedding_provider is None:
        return None
    if client() is None:
        raise Unsupported("embedding requests require a private local collection")
    return _local_provider()


def embedding_model():
    from gsuid_core.ai_core.rag import base

    if base.embedding_model is None:
        return None
    model = base.embedding_model
    if type(model) is not base._EmbeddingModelWrapper or model.provider is not provider():
        raise Unsupported("tool embedding must use the current store's local provider")
    return model


def backups(collection, *, write=False):
    """Migration snapshots are private to the principal that owns the collection."""
    from gsuid_core.data_store import AI_CORE_PATH
    from plugin_ai.files import PrivateFolder
    from plugin_ai.planning import partition_name
    from plugin_ai.store import owner

    if (not isinstance(collection, str) or not re.fullmatch(r"[\w.-]{1,150}", collection)
            or collection in {".", ".."} or collection.endswith(".")):
        raise Unsupported("invalid private collection")
    folder = PrivateFolder(AI_CORE_PATH, Path("migration_backups") / partition_name(), owner(write=write))
    folder.checked(folder.path)
    return folder


def backup_file(path, collection, *, write=False):
    folder = backups(collection, write=write)
    checked_path = folder.checked(path)
    if (checked_path.parent != folder.path
            or not re.fullmatch(re.escape(collection) + r"_\d{8}T\d{6}Z\.json", checked_path.name)):
        raise Unsupported("invalid migration backup target")
    return checked_path


def image_file(path):
    from gsuid_core.ai_core import skill_files
    from gsuid_core.data_store import get_res_path
    from plugin_ai.skills import _plain

    skill_files.check()
    path = Path(path).absolute()
    for root in (skill_files.source, get_res_path(skill_files.plugin)):
        if not path.is_relative_to(root):
            continue
        cursor = root
        _plain(root)
        for part in path.relative_to(root).parts:
            if part in {".", ".."} or ":" in part or part.endswith((".", " ")):
                raise Unsupported("invalid image path")
            cursor = cursor / part
            _plain(cursor)
        if cursor.resolve() != cursor or cursor.suffix.lower() not in {
            ".png", ".jpeg", ".jpg", ".webp", ".bmp", ".gif", ".avif"
        }:
            break
        return cursor
    raise Unsupported("image outside the plugin's own resources")


def _clear(instance, inner):
    # The SDK owns no disk files or network transport in :memory: mode.
    local = inner._client
    local.collections.clear()
    local.aliases.clear()
    vars(instance).pop("_embedding_state", None)
    instance._client = None


async def close(instance):
    from gsuid_core import ai_core

    checked(instance)
    _, _, inner = ai_core._local_vectors.pop(instance)
    _clear(instance, inner)
    await inner.close()


async def close_all(core):
    async with AsyncExitStack() as stack:
        for instance, (_, _, inner) in vars(core).pop("_local_vectors", {}).items():
            stack.push_async_callback(inner.close)
            _clear(instance, inner)


def retire(core):
    # A synchronous reinstall can happen without the normal stop lifecycle.
    for instance, (_, _, inner) in vars(core).get("_local_vectors", {}).items():
        _clear(instance, inner)


async def gather(*calls):
    # Owner-bound services are callable on the delivery task only. Preserve
    # input order without lending a credential to an asyncio.gather task.
    try:
        return [await call for call in calls]
    finally:
        for call in calls:
            call.close()
