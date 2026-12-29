"""Native/worker comparison for plugin extension APIs, using no model or transport."""

from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import patch

from contracts.support.worker_cases import denied_call, refused


def embedding_scores():
    from gsuid_core.ai_core.configs.ai_config import local_embedding_config
    from gsuid_core.ai_core.rag import base
    from gsuid_core.ai_core.rag.embedding.base import EmbeddingProvider
    from gsuid_core.ai_core.rag.embedding.local import resolve_fastembed_model_spec
    from gsuid_core.ai_core.rag.embedding.static_mmap import find_known_static_model

    class MetadataOnly(EmbeddingProvider):
        dimension = 256

        def embed_sync(self, texts):
            raise AssertionError("model execution is outside this test")

    blink = "minishlab/blink-multilingual-64M-int8"
    assert blink in local_embedding_config.get_config("embedding_model_name").options
    assert find_known_static_model("  " + blink.upper()) == find_known_static_model(blink)
    assert find_known_static_model("unlisted") is None
    specs = [resolve_fastembed_model_spec(name) for name in (blink, "minishlab/potion-retrieval-32M")]
    assert [spec.static_max_tokens for spec in specs] == [8192, 512]
    assert [spec.dense_score_scale for spec in specs] == [0.55, 0.70]
    assert base.embedding_provider is None and base.get_dense_score_scale() == MetadataOnly().dense_score_scale == 1.0
    assert MetadataOnly().model_identifier.endswith(".MetadataOnly")
    scores = []
    for scale in (0, 2, 1, *(spec.dense_score_scale for spec in specs)):
        with patch.object(base, "embedding_provider", SimpleNamespace(dense_score_scale=scale)):
            effective = base.get_dense_score_scale()
            assert effective == (scale if 0 < scale <= 1 else 1.0)
            thresholds = (0, 0.1, 0.85, 0.92, 1)
            raw = [base.scale_dense_threshold(value) for value in thresholds]
            assert sorted(set(raw)) == raw
            for expected, value in zip(thresholds, raw):
                assert abs(base.calibrate_dense_score(value) - expected) < 0.0002
            scores.append([effective, raw, base.calibrate_dense_score(1.2), base.calibrate_dense_score(-0.1)])
    assert base.embedding_provider is None
    return dict(specs=[asdict(spec) for spec in specs], scales=scores)


def chunk_checks():
    from gsuid_core.ai_core.rag import chunking as split

    assert split.current_max_input_tokens() == 512
    assert split.embed_char_budget() == split.EMBED_CHAR_BUDGET
    assert split.embed_char_budget(12) == split.MIN_CHUNK_SIZE
    text = "# 季度报告\n" + "本季度库存变化。销售与进货统计！" * 12 + "\n## 数据\n\n" + "x" * 186
    pieces = split.pieces_for_embed(text, title="季报", tags=["销售", "库存"], budget=92, overlap=6)
    assert len(pieces) > 1 and all(isinstance(p, split.EmbedPiece) and len(p.embed_text) <= 92 for p in pieces)
    prefix = split.embed_prefix("季报", ["销售", "库存"])
    assert all(p.embed_text.startswith(prefix) for p in pieces)
    assert len(split.shrink_prefix("x" * 500, 100)) <= 25
    ids = split.logical_chunk_ids("doc", len(pieces))
    assert ids[0] == "doc#0" and split.logical_chunk_ids("doc", 1) == ["doc"]
    stored = split.chunk_method_hash("old")
    assert split.should_skip_rebuild(stored, len(ids), "old", len(ids))
    assert not split.should_skip_rebuild(stored, len(ids), "new", len(ids))
    kept = set()
    assert not split.keep_ids_after_rebuild(kept, old_ids=["old"], new_ids=ids, vectors=[None] * len(ids))
    assert kept == {"old"}
    kept.clear()
    assert split.keep_ids_after_rebuild(kept, old_ids=["old"], new_ids=ids, vectors=[[0.5]] * len(ids))
    assert kept == set(ids)
    return dict(
        pieces=[asdict(p) for p in pieces], stamp=split.chunker_stamp(), method=stored,
        uniform=[split.stored_hash_uniform(v) for v in ([], ["x", "x"], ["x", "y"])],
        prose=split.chunk_body(text, room=112), split=split.split_text(text, max_chars=85),
        sections=split.document_bodies(full_text="", sections=["章节", "词" * 91], title="序", tags=[],
                                       budget=70, overlap=10),
    )


async def search_checks():
    from fixture.extension import sample_tools
    from gsuid_core.ai_core import agent_node, register
    from gsuid_core.ai_core.agent_node import semantic_routing as route
    from gsuid_core.ai_core.rag import sparse, tool_lexical as lex
    from gsuid_core.ai_core.rag.qmodels import SparseVector

    docs = sample_tools()
    assert lex.has_cjk("排名") and not lex.has_cjk("report")
    lex.rebuild_index({})
    assert not lex.lexical_scores("销售")
    lex.ensure_index(docs)
    index = lex.ToolBM25Index()
    index.rebuild(docs)
    assert index.size == 2
    scores = lex.lexical_scores("库存")
    assert scores == index.scores("库存") and set(scores) == set(docs)
    assert set(index.scores("库存", allowed={"chart"})) == {"chart"}
    assert lex.lexical_scores("销售", allowed=set()) == {}
    matches = lex.rrf_fuse(["inventory", "chart"], scores)
    assert set(matches) == set(docs)
    # Explicit lexical ranking is local. Native AI-off sparse embedding returns
    # one None per input and never fabricates stored vectors.
    texts = ["库存", "alpha", ""]
    assert sparse.sparse_embed_batch([]) == []
    assert sparse.sparse_embed_batch(texts) == await sparse.sparse_embed_batch_async(texts) == [None] * 3
    assert await sparse.sparse_embed_single("hello") is None
    empty = SparseVector(indices=[], values=[])
    assert not empty.indices and not empty.values
    node = agent_node.AgentNode("warehouse", "仓库", "summary", tool_names=list(docs), match_keywords=["库房"])
    agent_node.register_agent_node(node)
    registry = register.get_registered_tools()
    assert "fixture" not in registry
    registry["fixture"] = docs
    try:
        assert register.get_all_tools().keys() >= docs.keys()
        assert register.get_tools_by_capability_domain("仓库") == [docs["inventory"]]
        assert not register.get_tools_by_capability_domain("") and not register.is_core_only_category("chart")
        covers = route.aggregate_node_covers(node)
        retrieval = route.build_node_retrieval_text(node)
        assert covers == ["销售", "库存", "进货"]
        assert await route.sync_agent_nodes() == 0
        assert await route.semantic_match_nodes("销售") == []
    finally:
        registry.pop("fixture")
        assert agent_node.unregister_agent_node(node.node_id)
    return dict(tokens=lex.tokenize("季度图表 Dept-A"), tools=lex.tokenize_tools("库存Q1报表"),
                lexical=scores, matches=matches, covers=covers, retrieval=retrieval)


async def batch_checks():
    from gsuid_core.ai_core.rag import base

    assert not base.is_enable_ai() and base.init_embedding_model() is None
    assert base.embedding_provider is base.embedding_model is base.client is None
    assert base.get_dimension() == base.DEFAULT_DIMENSION
    errors = []
    for getter in (base.get_strict_dimension, base.ensure_embedding_dimension):
        try:
            if getter is base.get_strict_dimension:
                getter()
            else:
                await getter()
        except RuntimeError as error:
            errors.append(str(error))
    assert len(errors) == 2
    calls, saved = [], []

    async def local_batch(rows):
        calls.append(list(rows))
        if len(rows) > 2 or "large" in rows:
            raise ValueError("payload too large")
        return [[float(len(row))] for row in rows]

    async def local_save(rows):
        await local_batch(rows)
        saved.extend(rows)

    async def wrong_size(rows):
        return []

    assert await base.embed_texts_with_backoff([], local_batch) == []
    assert await base.upsert_points_with_backoff([], local_save) == 0 and not calls
    rows = ["a", "bb", "large", "ccc"]
    vectors = await base.embed_texts_with_backoff(rows, local_batch, initial_batch_size=4)
    assert vectors == [[1.0], [2.0], None, [3.0]]
    assert await base.upsert_points_with_backoff(rows, local_save, initial_batch_size=4) == 3
    assert saved == ["a", "bb", "ccc"]
    try:
        await base.embed_texts_with_backoff(rows, wrong_size)
    except RuntimeError as error:
        errors.append(str(error))
    assert len(errors) == 3
    return dict(errors=errors, batches=calls, sizes=[base.get_rag_embed_batch_size(), base.get_rag_upsert_batch_size()])


async def kit_checks():
    from fixture.extension import ReportKit
    from gsuid_core.ai_core import hooks, kits, register
    from gsuid_core.ai_core.kits import compose

    count = hooks.hook_count()
    assert not kits.list_kits() and await kits.load_enabled_kits() == []
    first = ReportKit("fixture.1", "mood", "平静", owns_tools=("chart",))
    second = ReportKit("fixture.2", "mood", "活泼", owns_tools=("inventory",))
    assert kits.is_known_slot(first.slot) and kits.slot_of(first.slot).exclusive
    labels = []
    try:
        for kit in (first, second):
            kits.register_agent_kit(kit)
            assert kits.get_kit(kit.kit_id) is kit and kit in kits.kits_for_slot(kit.slot)
            assert kits.enable_kit(kit.kit_id) and hooks.hook_count() == count + 2
            assert not kits.enable_kit(kit.kit_id)
            assert kits.occupants_of(first.slot) == (kit.kit_id,)
            ctx = hooks.AgentHookContext(point=hooks.AgentHookPoint.COMPOSE_CONTEXT)
            assert not hooks.hooks_enabled()
            assert await compose.compose_dynamic_context(ctx) == ("", False)
            # Inspect the fixture's own callbacks directly, without enabling
            # the agent loop or dispatching any other plugin's hooks.
            for point in (hooks.AgentHookPoint.COMPOSE_CONTEXT, hooks.AgentHookPoint.AFTER_CONTEXT):
                callback, = [r for r in hooks.hooks_for(point) if r.kit_id == kit.kit_id]
                ctx.point = point
                await callback.func(ctx)
            text, actionable = await compose.compose_dynamic_context(ctx)
            assert not actionable and kit.display_name in text and "插件提示" in text
            assert register.find_tool_base(kit.owns_tools[0]) is not None
            labels.append(text)
        assert register.find_tool_base("chart") is None
        assert kits.unload_all_kits() == 1 and not kits.unload_all_kits()
        assert hooks.hook_count() == count and register.find_tool_base("inventory") is None
        fixed = next(slot for slot in kits.KIT_SLOTS if slot.sealed)
        for name in ("primary", "secondary"):
            kits.register_agent_kit(ReportKit(name, fixed.name, name))
        assert kits.enable_kit("primary")
        try:
            kits.enable_kit("secondary")
        except kits.KitSlotError:
            assert kits.occupants_of(fixed.name) == ("primary",)
        else:
            raise AssertionError("sealed kit replaced")
        assert kits.disable_kit("primary") and not kits.disable_slot(fixed.name)
        ctx = hooks.AgentHookContext(point=hooks.AgentHookPoint.ASSEMBLE_TOOLS)
        ctx.ensure_tools("chart", "chart", "inventory")
        ctx.drop_tools("other", "other")
        assert ctx.ensured_tools == ["chart", "inventory"] and ctx.dropped_tools == ["other"]
        try:
            ctx.set_context_block("mood", "invalid")
        except hooks.HookCapabilityError:
            assert not ctx.blocks
        else:
            raise AssertionError("tool assembly wrote a context block")
    finally:
        kits.unload_all_kits()
        kits.clear_kits()
        register.get_registered_tools().pop("fixture", None)
    return labels


def entity_checks():
    from gsuid_core.ai_core import entity_index as index

    shared = "库存"
    specific = "仓库库存"
    for owner in ("fixture", "fixture", "second"):
        index.register_entity_surface(shared, owner + "-count", owner)
    index.register_entity_surface(specific, "inventory", "fixture")
    ref = index.lookup_surface(shared)
    assert index.get_entity_index()[shared] is ref
    assert isinstance(ref, index.EntityRef) and ref.is_ambiguous and len(ref.bindings) == 2
    assert ref.canonical_for("fixture") == "fixture-count" and not ref.canonical_for("missing")
    assert index.plugins_in_text(shared) == []
    assert index.find_entities_in_text(specific) == [index.lookup_surface(specific)]
    assert index.lock_plugin(specific, "") == index.PluginLock("fixture", True)
    assert index.sole_background_plugin("", specific) == "fixture"
    assert index.lock_plugin("", specific) == index.PluginLock("fixture", False)
    return [index.format_alias_bindings(term) for term in (shared, specific)]


async def knowledge_checks():
    from gsuid_core.ai_core import rag, register
    from gsuid_core.ai_core.models import ManualKnowledgeBase, ManualKnowledgeUpdate
    from gsuid_core.ai_core.rag import knowledge, image_rag, shell as disabled

    row = ManualKnowledgeBase(id="local", title="初稿", plugin="fixture", content="文档", tags=["a"], source="plugin")
    assert register.add_manual_knowledge(row) and row["source"] == "manual"
    assert not register.add_manual_knowledge(row)
    update = ManualKnowledgeUpdate(id="wrong", source="wrong", title="修订", tags=["b"])
    assert register.update_manual_knowledge(row["id"], update)
    updated = register.get_manual_entity(row["id"])
    assert updated == {**row, "title": "修订", "tags": ["b"]} and updated in register.get_manual_entities()
    assert register.delete_manual_knowledge(row["id"]) and not register.delete_manual_knowledge(row["id"])
    assert not register.update_manual_knowledge(row["id"], update)
    assert not register.get_image_entities() and register.get_image_entity("missing") is None
    assert register.unregister_entities_of_plugin("fixture") == 0
    # The native disabled-AI shell is intentionally different from the local
    # manual registry. Neither the shell nor this test runs a vector store.
    assert not disabled.ai_enabled()
    assert register.ai_skill("unused-skills", plugin="fixture") is None
    assert knowledge.__name__ in disabled.SHELL_MODULES and image_rag.__name__ in disabled.SHELL_MODULES
    shell = [await knowledge.query_knowledge("local"), await rag.search_tools("local"),
             await image_rag.search_images("local"), await rag.get_image_list(), await rag.sync_knowledge(),
             rag.build_knowledge_text(row), image_rag.build_image_text(row)]
    assert shell == [[], [], [], [], None, None, None]
    return dict(manual=updated, shell=shell, alias=entity_checks())


def declaration_checks():
    from gsuid_core.ai_core import mcp
    from gsuid_core.ai_core.configs import provider_presets
    from gsuid_core.ai_core.mcp import config_manager, credential_store, mcp_presets, transport

    assert mcp.MCP_PRESETS is mcp_presets.MCP_PRESETS
    assert mcp.McpServerStatus is transport.McpServerStatus
    shared = config_manager.suggest_shared_env_keys({"API_HOST": "", "API_KEY": "", "PATH": "", "TOKEN_URL": ""})
    assert shared == ["API_HOST", "PATH"]
    assert credential_store.sanitize_creds({" k ": " v ", "empty": " "}) == {"k": "v"}
    assert credential_store.mask_token_tail("test") == "****"
    assert credential_store.mask_token_tail("synthetic") == "****etic"
    assert not credential_store.looks_suspicious_token("ordinary words")
    presets = provider_presets.list_provider_presets()
    assert tuple(presets) == provider_presets.PROVIDER_PRESETS
    labels = [row["id"] for row in presets]
    presets[0]["recommended_models"].clear()
    assert provider_presets.list_provider_presets()[0]["recommended_models"]
    return dict(shared=shared, mcp=[p["name"] for p in mcp.MCP_PRESETS], providers=labels)


def attribution_checks(sdk_tools):
    from gsuid_core.ai_core.configs import attribution as attrs, provider_config_manager as config, request_headers

    options = dict(config_full_name="openai++local", task_level="low", scope=("example", "fixture", "app"),
                   session_id="session", create_by="TEST")
    profile = config.get_provider_config("openai", "local")
    assert attrs.split_provider_config_name("local") == ("openai", "local")
    assert attrs.resolve_attribution_settings(**options) is None
    assert profile.set_config("end_user_id_salt", "test-only")
    assert profile.set_config("forward_end_user_id", "hashed")
    assert attrs.read_forward_config("local") == ("hashed", "test-only")
    default = attrs.resolve_attribution_settings(**options)
    assert default["openai_user"] == attrs.hash_end_user_id("fixture", "test-only")
    assert attrs.resolve_attribution_settings(**dict(options, scope=None)) is None
    calls = []

    def resolve(request):
        assert isinstance(request, attrs.AttributionRequest)
        assert attrs.default_attribution(request, "test-only").end_user_id == attrs.default_end_user_id(request)
        calls.append(request.task_level)
        return attrs.CallAttribution(extra_headers={"X-Fixture": "extension"})

    assert attrs.get_attribution_resolver() is None
    attrs.register_attribution_resolver(resolve)
    try:
        assert attrs.get_attribution_resolver() is resolve
        headers = attrs.resolve_attribution_headers(**options)
        assert headers == {"X-Fixture": "extension"}
        custom = attrs.resolve_attribution_settings(**options)
        assert custom == {"extra_headers": headers}
        merged = None
        if sdk_tools:
            merged = request_headers.resolve_model_request_settings(
                **options, base_settings={"temperature": 0.25, "extra_headers": {"x-fixture": "old"}},
            )
            assert merged["temperature"] == 0.25 and merged["extra_headers"]["X-Fixture"] == "extension"
            assert "x-fixture" not in merged["extra_headers"]
    finally:
        attrs.unregister_attribution_resolver()
    assert attrs.get_attribution_resolver() is None
    return dict(default=default, custom=custom, merged=merged, calls=calls)


async def extension_checks(sdk_tools):
    return dict(chunking=chunk_checks(), search=await search_checks(), kits=await kit_checks(),
                knowledge=await knowledge_checks(), declarations=declaration_checks(),
                batches=await batch_checks(), attribution=attribution_checks(sdk_tools))


async def verify_extension_boundaries():
    """Retain real plugin references across retirement, independent of module lookup."""
    from importlib.util import find_spec

    from fixture.extension import ReportKit, sample_tools
    from gsuid_core.ai_core import entity_index, kits, register
    from gsuid_core.ai_core.agent_node import semantic_routing as route
    from gsuid_core.ai_core.configs import attribution as attrs, request_headers
    from gsuid_core.ai_core.mcp import config_manager
    from gsuid_core.ai_core.rag import base, chunking, knowledge, tool_lexical as lex

    options = dict(config_full_name="openai++local", task_level="low", scope=None, session_id="", create_by="TEST")
    if find_spec("pydantic_ai") is None:
        denied_call(lambda: request_headers.resolve_model_request_settings(**options))

    def denied(request):
        raise PermissionError("fixture")

    async def forbidden(rows):
        raise PermissionError("413")

    for run in (base.embed_texts_with_backoff, base.upsert_points_with_backoff):
        try:
            await run(["fixture"], forbidden)
        except PermissionError:
            continue
        raise AssertionError("batch retried or suppressed a denied operation")

    attrs.register_attribution_resolver(denied)
    try:
        attrs.resolve_attribution_headers(**options)
    except PermissionError:
        pass
    else:
        raise AssertionError("resolver swallowed a permission denial")
    kit = ReportKit("fixture.retire", "mood", "fixture")
    kits.register_agent_kit(kit)
    assert kits.enable_kit(kit.kit_id)
    assert register.add_manual_knowledge(dict(id="retire", title="fixture", plugin="fixture", content="fixture"))
    index = lex.ToolBM25Index()
    index.rebuild(sample_tools())
    assert index.scores("库存")
    query = knowledge.query_knowledge
    surfaces = entity_index.get_entity_index()
    assert "库存" in surfaces

    async def retired():
        assert not surfaces
        assert not kits.registry._KITS and not kits.registry._OCCUPANTS
        assert not register._MANUAL_ENTITIES and attrs._resolver is None
        assert lex._INDEX is None and not route._NODE_VECTORS
        for action in (
            lambda: chunking.split_text("late"), lambda: index.scores("late"),
            lambda: lex.lexical_scores("late"), lambda: config_manager.suggest_shared_env_keys({}),
            lambda: kits.enable_kit(kit.kit_id), register.get_manual_entities, attrs.get_attribution_resolver,
        ):
            denied_call(action)
        for callback in (query, route.semantic_match_nodes, lambda _: base.embed_texts_with_backoff([], forbidden)):
            with refused():
                await callback("late")

    return retired
