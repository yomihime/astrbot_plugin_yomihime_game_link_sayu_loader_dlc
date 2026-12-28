"""Compare an offline tool-enabled plugin against the native tool registry."""

import json
import sys
from contextlib import nullcontext
from copy import deepcopy
from importlib.util import find_spec
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from contracts.support.native_contract import offline

PLUGIN = "LocalTools"


async def tool_search(catalogue, *, loader, plugin):
    from gsuid_core.ai_core.rag import base, embedding_migration, reranker, tools
    from gsuid_core.ai_core.rag.embedding.base import EmbeddingProvider
    from gsuid_core.ai_core.rag.embedding_registry import (
        EmbeddingProviderEntry,
        register_embedding_provider,
    )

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

                knowledge = await check_knowledge(loader)
                return checks, {"count": count, "hits": result, "images": images, "knowledge": knowledge}
        finally:
            await client.close()


async def image_index(plugin, loader):
    from gsuid_core.ai_core.rag import collection_migration as migration
    from gsuid_core.ai_core.rag import image_rag
    from gsuid_core.data_store import get_res_path
    from PIL import Image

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


async def check_knowledge(loader):
    from gsuid_core.ai_core import rag, register
    from gsuid_core.ai_core.database.models import AIKnowledgeChunk
    from gsuid_core.ai_core.rag import knowledge as kb

    if not loader:
        from gsuid_core.utils.database import base_models

        await base_models.init_database()
    original = register._ENTITIES[:]
    try:
        register._ENTITIES.clear()
        item = dict(id="local-a", title="Reference", plugin="LocalTools", type="note",
                    category="labels", content="show label", tags=["entry"])
        text = rag.build_knowledge_text(item)
        register.ai_entity(dict(item))
        register.ai_entity(dict(item, id="local-b", title="Other", content="replace label"))
        await rag.init_knowledge_collection()
        await rag.sync_knowledge()
        await rag.sync_knowledge()
        names = await kb.list_knowledge_plugins()
        assert names == ["LocalTools"]
        page = await kb.get_manual_knowledge_list(limit=1, source_filter="plugin", plugin="LocalTools")
        assert page["total"] == 2 and page["next_offset"] == 1
        assert (await kb.get_manual_knowledge_list(offset=1, limit=1))["next_offset"] is None
        hits = await rag.query_knowledge("show label", plugin_filter=names, category_filter="labels")
        assert hits and hits[0].payload["id"] == "local-a"
        assert await rag.query_knowledge("show label", exclude_plugins=names) == []
        assert await rag.query_knowledge("show label", exclude_sources=["plugin"]) == []
        assert kb.prefer_named_entity_hits("show label", hits) == hits
        register.unregister_entities_of_plugin("LocalTools")
        register.ai_entity(dict(item, content="identify label"))
        await rag.sync_knowledge()
        assert await kb.get_manual_knowledge_detail("local-b") is None
        assert (await kb.get_manual_knowledge_detail("local-a"))["content"] == "identify label"

        await AIKnowledgeChunk.ensure_table()
        doc = await kb.add_knowledge_document(doc_id="local-doc", title="Private note",
                                              items=[{"content": "show"}, {"content": "replace"}])
        assert doc["written"] and doc["written"] == doc["total_chunks"]
        manual = dict(id="local-c", title="Notes", content="identify")
        assert await kb.add_manual_knowledge_to_db(manual)
        assert await kb.update_manual_knowledge_in_db("local-c", {"content": "show note"})
        assert (await AIKnowledgeChunk.get_by_id("local-c")).content == "show note"
        sql = await kb.get_manual_knowledge_list(source_filter="manual", doc_id="local-doc")
        assert sql["total"] == doc["written"] == len(await AIKnowledgeChunk.list_by_doc("local-doc"))
        found = await kb.search_manual_knowledge("show", source_filter="manual")
        assert any(row["id"] == "local-c" for row in found)
        exported = sorted([json.loads(row) async for row in kb.iter_export_manual_knowledge()],
                          key=lambda row: row["id"])
        assert await kb.delete_manual_knowledge_from_db("local-c")
        assert (await kb.delete_knowledge_document("local-doc"))["deleted_chunks"] == doc["written"]
        assert await AIKnowledgeChunk.id_set() == set()
        restored = await kb.import_manual_knowledge(exported)
        assert restored["written"] == len(exported)
        report = await kb.deep_reconcile_manual_knowledge()
        assert report["consistent"]
        await kb.reconcile_manual_knowledge()
        if loader:
            from plugin_bindings import binding_scope
            from port_errors import Unsupported

            stream = kb.iter_export_manual_knowledge()
            await anext(stream)
            with binding_scope("stranger", "local", True, writable=True):
                assert not await AIKnowledgeChunk.id_set()
                for call in (anext(stream), rag.query_knowledge("show"), kb.delete_knowledge_document("local-doc")):
                    with TestCase().assertRaises(Unsupported):
                        await call
            with binding_scope("reader", "local", True), TestCase().assertRaises(Unsupported):
                await kb.delete_knowledge_document("local-doc")
            with TestCase().assertRaises(Unsupported):
                await kb.delete_knowledge_document("local-a")
            with TestCase().assertRaises(Unsupported):
                await kb.add_manual_knowledge_to_db(dict(manual, id="local-a"))
            assert (await kb.get_manual_knowledge_detail("local-a"))["source"] == "plugin"
            with TestCase().assertRaises(Unsupported):
                await kb.add_knowledge_document(doc_id="invalid", title="KnownEntity", tags=["KnownEntity"],
                                                full_text="should remain private")
            assert not await AIKnowledgeChunk.list_by_doc("invalid")
            assert await kb.get_manual_knowledge_detail("invalid#0") is None
        return dict(text=text, names=names, hits=[p.payload["id"] for p in hits], doc=doc,
                    sql=sql, exported=exported, restored=restored, report=report)
    finally:
        register._ENTITIES[:] = original
        if not loader:
            await base_models.engine.dispose()


async def observe(plugin, loader):
    from gsuid_core.ai_core import gate, register, trigger_bridge
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.models import Event
    from pydantic_ai import RunContext
    from pydantic_ai.usage import RunUsage

    event = Event(
        user_id="reader", user_type="direct", user_pm=6, bot_id="local",
        bot_self_id="receiver", msg_id="one", text="original",
    )

    def context(ev):
        return RunContext(
            deps=ToolContext(ev=ev, allow_user_outbound=False), model=None, usage=RunUsage()
        )

    assert plugin.calls == ["ready"] and await register.run_ai_register_hooks() == 0
    assert gate.is_ai_enabled()
    assert await plugin.local_words(context(event), text=" text ") == "TEXT"
    names = ("local_words", "show_label", "replace_label", "identify_item")
    catalogue = [register.find_tool_base(n) for n in names]
    assert all(catalogue)
    _, show, edit, match = catalogue
    assert {n for n in names if n in trigger_bridge._MCP_TRIGGER_REGISTRY} == set(names[1:])
    assert show.check_in_wrapper and not match.code_callable
    assert edit.effective_pm() == 3
    schema = show.tool.function_schema.json_schema
    assert schema["properties"]["command"]["enum"] == ["show", "show all", ""]
    ctx = context(event)
    result = [await show.tool.function(ctx, text="show all blue", at_user_id="<@friend>")]
    assert "show all|blue" in result[0]
    assert plugin.calls[-1] == ["reader", "show all", "blue", "friend", 6]
    assert event.text == "original"
    if loader:
        from port_errors import Unsupported
        from target_transport import UnsupportedMessage, command_reply

        with TestCase().assertRaises(Unsupported):
            gate.require_ai_enabled("llm_model")
        command = command_reply(dict(
            adapter_id="local", bot_self_id="receiver", actor_id="reader",
            message_id="one", conversation_kind="direct",
        ), ordered=True)
    else:
        command = nullcontext()

    with command:
        result.append(await show.tool.function(ctx, text="red", command="show"))
        result.append(await show.tool.function(ctx, text="red", command="other"))
        result.append(await edit.tool.function(ctx))
        result.append(await match.tool.function(ctx, text="item=book"))
        assert len(plugin.calls) == 4 and "book" in result[-1]
        assert "changed" not in plugin.calls
        if loader:
            forged = deepcopy(event)
            forged.user_pm = 0
            with TestCase().assertRaises(Unsupported):
                await edit.tool.function(context(forged))
            forged.user_pm = 6
            forged.user_id = "another"
            with TestCase().assertRaises(UnsupportedMessage):
                await show.tool.function(context(forged), text="foreign")
    retrieval, index = await tool_search(catalogue, loader=loader, plugin=PLUGIN)
    return {
        "retrieval": retrieval,
        "index": index,
        "schema": schema,
        "tools": [[tb.name, tb.plugin, tb.category, tb.covers, tb.aliases, tb.effective_pm()] for tb in catalogue],
        "output": result,
        "calls": plugin.calls,
    }


OPTIONAL_DEPENDENCIES = {"index": ("qdrant_client", "sdk unavailable")}


async def exercise(side, archive):
    sys.addaudithook(offline)
    work = Path.cwd()
    source = work / "gsuid_core/plugins"
    folder = source / PLUGIN
    folder.mkdir(parents=True)
    fixture = Path(__file__).resolve().parents[3] / "tests/trigger_tool_fixture.py"
    (folder / "__init__.py").write_bytes(fixture.read_bytes())
    if side == "native":
        sys.path.insert(0, str(work))
        from gsuid_core.ai_core.configs.ai_config import ai_config
        from gsuid_core.ai_core.register import run_ai_register_hooks
        from gsuid_core.gss import gss

        assert ai_config.set_config("enable", True)
        entry, = gss.load_plugin(folder)
        plugin = gss.cached_import(*entry)
        assert await run_ai_register_hooks() == 1
        return await observe(plugin, False)

    sys.path.insert(0, str(archive))
    import game_profile
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from sayu_compat import install
    from service_settings import management_scope

    assert game_profile.PACKAGE == PLUGIN and game_profile.OFFLINE and game_profile.LOCAL_AI_TOOLS
    data = work / "data"
    install(PLUGIN, "", data, source_root=source, runtime_mode="package")
    def fail_import(name, exc):
        raise ImportError(name) from exc

    runtime = PluginRuntime(data, on_import_error=fail_import)
    with management_scope(writable=True):
        await runtime.start(source, PLUGIN)
    try:
        from gsuid_core.ai_core import register, trigger_bridge
        plugin = sys.modules[next(iter(runtime.modules))]
        result = await observe(plugin, True)
        old = register.find_tool_base("show_label")
    finally:
        await runtime.stop()
    assert not trigger_bridge._MCP_TRIGGER_REGISTRY and not register._TOOL_REGISTRY
    with TestCase().assertRaises(Unsupported):
        old.effective_pm()
    with TestCase().assertRaises(Unsupported):
        await old.tool.function(None, text="retired")
    return result
