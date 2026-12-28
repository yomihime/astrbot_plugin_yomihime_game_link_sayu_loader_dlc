"""Paired plugin registry and private SQL/vector knowledge operations."""

import json
from unittest import TestCase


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
