"""Use a plugin-owned, deterministic embedding provider with the real tool registry."""

from contextlib import nullcontext
from importlib.util import find_spec
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch


async def tool_search(catalogue, *, loader, plugin):
    from gsuid_core.ai_core.rag import base, embedding_migration, reranker, tools
    from gsuid_core.ai_core.rag.embedding.base import EmbeddingProvider
    from gsuid_core.ai_core.rag.embedding_registry import EmbeddingProviderEntry, register_embedding_provider

    reranker.reset_reranker()
    assert not base.is_enable_rerank()
    assert await reranker.rerank_results("test", [], 2) == []
    checks = {
        "calibration": [
            reranker.calibrate_rerank_score(score, model_name=name)
            for score in (-1, 0.3, 0.9, 1.5) for name in ("", "BAAI/bge-reranker-base", "unknown")
        ],
        "endpoints": [reranker.RemoteRerankerProvider(url, "", "fixture")._build_url()
                      for url in ("https://example.invalid/", "https://example.invalid/v1/rerank")],
        "main": [tool.name for tool in await tools.get_main_agent_tools()],
    }
    items = {item.name: item for item in catalogue}
    await tools.sync_tools(items)
    with TestCase().assertRaises(RuntimeError):
        await tools.search_tools("show")
    if find_spec("qdrant_client") is None:
        assert loader
        return checks, "sdk unavailable"
    from gsuid_core.ai_core.rag.qlocal import LocalQdrant

    class Labels(EmbeddingProvider):
        @property
        def dimension(self):
            return 4

        @property
        def max_input_tokens(self):
            return 8192

        @property
        def model_identifier(self):
            return "test:labels"

        def embed_sync(self, texts):
            return [[float("show" in s), float("replace" in s), float("identify" in s), 0.1] for s in texts]

    if loader:
        from plugin_bindings import binding_scope
        from port_errors import Unsupported
        owner = binding_scope("reader", "local", True, writable=True)
    else:
        owner = nullcontext()
    register_embedding_provider(EmbeddingProviderEntry("local_index", Labels, plugin=plugin))
    engine = Labels()
    with owner, patch.object(base, "embedding_provider", engine), patch.object(
        base, "embedding_model", base._EmbeddingModelWrapper(engine)
    ):
        client = LocalQdrant(Path(":memory:"))
        try:
            with patch.object(base, "client", client):
                key = base.TOOLS_COLLECTION_NAME
                await tools.init_tools_collection()
                await tools.sync_tools(items)
                count = (await client.count(collection_name=key)).count
                assert count == len(items)
                await tools.sync_tools(items)
                assert (await client.count(collection_name=key)).count == count
                assert not embedding_migration.is_collection_embedding_stale(key)
                embedding_migration.mark_collection_embedding_synced(key, pending_backfill=True)
                assert embedding_migration.is_collection_pending_backfill(key)
                assert embedding_migration.is_collection_embedding_stale(key, fingerprint="older")
                embedding_migration.clear_collection_pending_backfill(key)
                assert not embedding_migration.is_collection_pending_backfill(key)
                result = {}
                for name, role in (("reader", 6), ("master", 0)):
                    found = await tools.search_tools("replace", threshold=0, rerank=False, user_pm=role)
                    result[name] = sorted(t.name for t in found)
                assert "show_label" in result["reader"]
                assert "replace_label" not in result["reader"] and "replace_label" in result["master"]
                if loader:
                    with binding_scope("stranger", "local", True, writable=True):
                        with TestCase().assertRaises(Unsupported):
                            await tools.search_tools("show")
                        with TestCase().assertRaises(Unsupported):
                            embedding_migration.load_embedding_state()
                    with patch.object(base, "embedding_model", object()), TestCase().assertRaises(Unsupported):
                        await tools.sync_tools(items)
                images = await image_index(plugin, loader)
                from contracts.ai.ai_knowledge_cases import check_knowledge

                knowledge = await check_knowledge(loader)
                return checks, {"count": count, "hits": result, "images": images, "knowledge": knowledge}
        finally:
            await client.close()


async def image_index(plugin, loader):
    from PIL import Image

    from gsuid_core.ai_core.rag import collection_migration as migration, image_rag
    from gsuid_core.data_store import get_res_path

    await image_rag.init_image_collection()
    folder = get_res_path(plugin)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "show.png"
    Image.new("RGB", (14, 12), "green").save(path)
    item = dict(id="example", name="show", path=str(path), content="show", tags=["show"], plugin=plugin)
    assert await image_rag.add_manual_image_to_db(item)
    found = await image_rag.search_images("show", plugin_filter=[plugin])
    assert found and Path(found[0].payload["path"]) == path
    assert not await image_rag.search_images("show", exclude_plugins=[plugin])
    assert await image_rag.get_image_path_by_query("show") == str(path)
    message = image_rag.load_image_from_path(str(path))
    assert message is not None and message.type == "image"
    payloads = [("first", {"summary": "first row"}), ("second", {"n": 3})]
    backup = await migration.save_payload_backup("demo", payloads)
    assert backup == migration.find_latest_payload_backup("demo")
    assert migration.load_payload_backup(backup, "demo") == payloads
    if loader:
        from plugin_bindings import binding_scope
        from port_errors import Unsupported

        with TestCase().assertRaises(Unsupported):
            image_rag.load_image_from_path(str(folder / "../other/a.png"))
        with binding_scope("another", "local", True, writable=True):
            assert migration.find_latest_payload_backup("demo") is None
            with TestCase().assertRaises(Unsupported):
                migration.load_payload_backup(backup, "demo")
            with TestCase().assertRaises(Unsupported):
                migration.remove_payload_backup(backup, "demo")
        with TestCase().assertRaises(Unsupported):
            await migration.save_payload_backup("../../outside", payloads)
    migration.remove_payload_backup(backup, "demo")
    assert not backup.exists()
    return {"found": len(found), "message": message.data, "removed": await image_rag.delete_image_from_db("example")}
