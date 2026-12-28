"""Compare native FileOS writes, cognition, pagination and cleanup on private offline SQLite."""

import asyncio
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
import re
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.ai.ai_fts_contract import reference  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402
from contracts.storage.orm_retention_contract import raises  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


def probes(script="tests/contracts/ai/ai_output_contract.py"):
    return (
        ("ai_core.planning.tool_output_helper", script, (
            "sanitize_for_persist content_sha256 fold_threshold should_persist_tool_return should_fold_for_model "
            "is_searchish_tool payload_is_long_structured fold_card_for_main_prompt persist_tool_return "
            "persist_and_fold_tool_return"
        )),
        ("ai_core.planning.tool_output_store", script, (
            "ToolOutputListItemDict PersistedHandleCard PersistedHandleCard.format looks_like_handle_card "
            "extract_info_summary extract_persist_title extract_inline_head rrf_fuse AIToolOutputRecord.list_admin "
            "AIToolOutputRecord.to_list_dict AIToolOutputRecord.list_admin_dicts AIToolOutputRecord.list_dicts_by_ids "
            "AIToolOutputRecord.distinct_tool_names AIToolOutputRecord.delete_by_ids "
            "AIToolOutputRecord.delete_by_root_task_ids AIToolOutputRecord.delete_expired "
            "tool_output_vectors_config tool_output_sparse_config artifact_vectors_config artifact_sparse_config "
            "backfill_artifact_vectors_from_sql backfill_tool_output_vectors_from_sql ensure_tool_output_collection "
            "index_tool_output_chunks search_tool_outputs delete_tool_output_index ensure_artifact_collection "
            "index_artifact search_artifacts_hybrid"
        )),
        ("ai_core.buildin_tools.web_search", script, "web_search_tool"),
        ("ai_core.cognition.distill", script, "distill_tool_output"),
        ("ai_core.cognition.hub", script, "maybe_attach_web_record"),
    )


def event(actor="reader", adapter="example"):
    from gsuid_core.models import Event

    return Event(user_id=actor, bot_id=adapter, bot_self_id="bot", user_type="direct", msg_id="msg")


async def settled(call):
    result = await call
    # The reference schedules SQL cognition and FTS after committing each
    # output. Wait for those real writes before reading the in-memory DB.
    pending = [task for task in asyncio.all_tasks()
               if task.get_coro().__name__ in {"_index_chunks_safe", "_index_tool_output_snapshots"}]
    if pending:
        await asyncio.gather(*pending)
    return result


async def search_body(keyword):
    from gsuid_core.ai_core.planning.outputs_fts import search_outputs_fts

    return (await search_outputs_fts(kind="tool_output", keyword=keyword, include_body=True))["doc_ids"]


async def web_result(ev):
    from gsuid_core.ai_core import web_search
    from gsuid_core.ai_core.buildin_tools.web_search import web_search_tool
    from gsuid_core.ai_core.cognition.nodes import AICogNode, AICogEdge, AICogAttachment, CogKind, CogEdgeKind
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.ai_core.planning.tool_output_store import AIToolOutputRecord as Record

    ctx = SimpleNamespace(deps=ToolContext(ev=ev, extra={"task_id": "task", "root_task_id": "web"}))
    query = "海湾路线"
    content = "港口编号 27，样例航线公开说明。" * 15
    provider = AsyncMock(return_value=[dict(title="海湾资料", content=content, url="https://example.invalid/a")])
    with patch.object(web_search, "web_search", provider):
        reply = await settled(web_search_tool(ctx, query))
        provider.assert_awaited_once_with(query=query, max_results=10)
    rid = re.search(r"\[persisted id=(to_[0-9a-f]{12})\]", reply)[1]
    row = await Record.get_by_id(rid)
    assert content in row.payload_inline and row.task_id == "task" and row.root_task_id == "web"
    assert row.scope_key == ev.session_id and row.owner_user_id == ev.user_id
    assert await search_body("港口") == [rid]
    node = await AICogNode.get(CogKind.TOOL_OUTPUT, rid)
    fact = await AICogNode.get(CogKind.FACT, f"tool:{rid}")
    assert node and node.handle == rid and node.title == query and node.owner_user_id == ev.user_id
    assert node.scope_key == "user_global:reader" and fact and fact.source == "self_action"
    assert (node.id, CogEdgeKind.DERIVED_FROM.value) in await AICogEdge.neighbors(fact.id)
    attachment, = await AICogAttachment.find_by_refs([rid])
    assert attachment.handle == rid and attachment.source == "web" and attachment.title == query
    return rid, [reply.replace(rid, "<id>"), row.payload_inline, node.summary, fact.summary, attachment.summary]


async def observe(native):
    from gsuid_core.ai_core.planning import tool_output_helper as helper, tool_output_store as store
    from gsuid_core.ai_core.planning import runtime, outputs_fts
    from gsuid_core.ai_core.planning.models import AIAgentTask
    from gsuid_core.ai_core.cognition.nodes import AICogNode, CogKind

    Record = store.AIToolOutputRecord
    ev = event()
    web_id, web = await web_result(ev)
    report = dict(web=web)
    body = "query: 报告 [fixture]\npassword=abcdefgh12345\n核对 51%_ " + "内容" * 2100 + "末尾凭据"
    clean = helper.sanitize_for_persist(body)
    assert "[REDACTED]" in clean and "abcdefgh12345" not in clean
    args = (ev, ev.session_id, "task", "root")
    persist = helper.persist_tool_return
    for tool, text in (("read_handle", body), ("lookup", "tiny"), ("search", "错误：" + body)):
        assert await persist(tool, text, *args) is None
    card = await settled(persist("lookup", body, *args))
    assert isinstance(card, store.PersistedHandleCard) and card.mime == "text/markdown"
    assert card.size_bytes == len(clean.encode()) and card.long_structured
    assert await persist("lookup", body.replace("abcdefgh12345", "abcdefg09876"), *args) == card
    distinct = await settled(persist("lookup2", body, *args))
    assert distinct.id != card.id
    rec = await Record.get_by_id(card.id)
    assert not rec.payload_inline and rec.content_hash == helper.content_sha256(clean)
    assert 29 <= (rec.expires_at - datetime.now()).days <= 30
    assert store.load_payload_text(payload_inline=None, payload_path=rec.payload_path) == (clean, None)
    assert set(await search_body("末尾凭据")) == {card.id, distinct.id}
    assert not await search_body("abcdefgh12345")
    from gsuid_core.ai_core.cognition import CogKind as SearchKind, CogScope, search_cognition

    scope = CogScope(user_id=ev.user_id, bot_id=ev.bot_id, bot_self_id=ev.bot_self_id)
    assert rec.summary.strip()
    sources = await search_cognition(rec.summary.strip()[:12], kinds=frozenset({SearchKind.TOOL_OUTPUT}), scope=scope)
    assert {item.handle for item in sources} == {card.id, distinct.id}
    report["sources"] = [item.source for item in sources]
    formatted = helper.fold_card_for_main_prompt(card, content=clean, render_allowed=False).format()
    assert store.looks_like_handle_card(formatted) and not helper.should_persist_tool_return("lookup", formatted)
    main = await settled(helper.persist_and_fold_tool_return("lookup", body, *args))
    cap = await settled(helper.persist_and_fold_tool_return("lookup", body, *args, create_by="Worker", fold_limit=900))
    assert card.id in main and card.id in cap and main != cap
    report["fold"] = [main.replace(card.id, "<id>"), cap.replace(card.id, "<id>")]
    report["card"] = [formatted.replace(card.id, "<id>"), store.extract_persist_title(clean),
                      store.extract_info_summary(clean), store.extract_inline_head(clean, max_chars=90)]
    report["decisions"] = [helper.fold_threshold(is_group=True), helper.fold_threshold(is_capability=True),
                           helper.should_fold_for_model(body), helper.is_searchish_tool("fetch"),
                           helper.payload_is_long_structured("x|y\n" * 30)]
    assert await settled(helper.persist_and_fold_tool_return("lookup", "记录短文本", *args)) is None
    ref = f"toolshort:{ev.session_id}:{helper.content_sha256('记录短文本')[:16]}"
    assert (await AICogNode.get(CogKind.FACT, ref)).summary == "记录短文本"
    await AIAgentTask.create_task("goal", ev.user_id, "user_global:reader", ev.bot_id, id="owned", session_id="sid")
    task_card = await settled(persist("lookup", "identical fallback", None, "", "owned", "other", min_chars=4))
    plan = runtime.PlanRunContext(task_id="adhoc", owner_user_id=ev.user_id, scope_key="user_global:reader")
    token = runtime.bind_plan_context(plan)
    try:
        plan_card = await settled(persist("lookup", "identical fallback", None, "", "", "other", min_chars=4))
    finally:
        runtime.reset_plan_context(token)
    assert task_card.id != plan_card.id
    report["fallback"] = [(await Record.get_by_id(c.id)).scope_key for c in (task_card, plan_card)]
    assert report["fallback"] == ["sid", "user_global:reader"]
    expired = Record(id="old", task_id="old", root_task_id="old", session_id="client", owner_user_id=ev.user_id,
                     scope_key="", tool_name="archive", date_str="2020-01-01", expires_at=datetime(2020, 1, 2))
    await Record.batch_insert_data([expired])
    rows, total = await Record.list_admin(keyword="51%_ root", limit=1, offset=1)
    assert total == 2 and len(rows) == 1
    items, count = await Record.list_admin_dicts(keyword="51%_ root", limit=1, offset=1)
    assert count == total and items == [rows[0].to_list_dict()]
    assert (await Record.list_admin_dicts(tool_name="archive")) == ([], 0)
    assert (await Record.list_admin(include_expired=True))[1] == 6
    selected = await Record.list_dicts_by_ids([web_id, "missing", card.id, web_id])
    assert [item["id"] for item in selected] == [web_id, card.id, web_id]
    report["admin"] = [await Record.distinct_tool_names(), [(r["has_payload_path"], r["has_inline"]) for r in selected]]
    assert await Record.delete_expired() == (1, ["old"])
    assert await Record.delete_expired() == (0, [])
    assert await Record.delete_by_ids([distinct.id, "missing"]) == (1, [distinct.id])
    assert await Record.delete_by_ids([distinct.id]) == (0, [])
    assert await Record.delete_by_root_task_ids(["root"]) == (1, [rec.payload_path], [card.id])
    assert await Record.delete_by_root_task_ids(["root"]) == (0, [], [])
    assert not Path(rec.payload_path).exists() and await Record.get_by_id(card.id) is None
    if native:
        await outputs_fts.sync_delete_docs("tool_output", [card.id, distinct.id])
    assert not await search_body("末尾凭据")
    report["vectors"] = await vectors()
    return report, web_id


async def vectors():
    from gsuid_core.ai_core.planning import tool_output_store as store

    configs = [store.tool_output_vectors_config(32), store.tool_output_sparse_config(),
               store.artifact_vectors_config(32), store.artifact_sparse_config()]
    report = [store.rrf_fuse([["a", "b"], ["b", "c"]])]
    for config in configs:
        report.append({key: {field: getattr(val, "value", val) for field, val in asdict(params).items()}
                       for key, params in config.items()})
    report.extend([await store.search_tool_outputs("text", owner_user_id="reader"),
                   await store.search_artifacts_hybrid("text", owner_user_id="reader"),
                   await store.backfill_artifact_vectors_from_sql(), await store.backfill_tool_output_vectors_from_sql()])
    assert report[-4:] == [[], [], (0, False), (0, False)]
    assert await store.ensure_tool_output_collection() is None
    assert await store.ensure_artifact_collection() is None
    assert await store.index_tool_output_chunks(["text"], {"id": "doc"}) is None
    assert await store.index_artifact(art_id="doc", summary="", text="body", owner_user_id="reader", scope_key="",
                                      date_str="", profile="") is None
    assert await store.delete_tool_output_index(["doc"]) is None
    return report


async def boundaries(rid):
    from gsuid_core.ai_core.cognition.hub import maybe_attach_web_record
    from gsuid_core.ai_core.cognition.nodes import AICogNode, CogKind
    from gsuid_core.ai_core.planning import tool_output_helper as helper, tool_output_store as store
    from gsuid_core.ai_core.rag import base
    from plugin_ai.planning import workspace
    from plugin_bindings import binding_scope
    from port_errors import Unsupported
    from target_transport import private_command_reply

    Record = store.AIToolOutputRecord
    args = ("lookup", "x" * 5000, event(), "", "", "")
    with raises(Unsupported):
        await Record.list_admin()
    with binding_scope("other", "example", True, writable=True):
        assert await Record.get_by_id(rid) is None
        assert await Record.delete_by_ids([rid]) == (0, [])
        with raises(Unsupported):
            await helper.persist_tool_return(*args)
        with raises(Unsupported):
            await Record.list_admin_dicts(owner_user_id="reader")
        with raises(Unsupported):
            await maybe_attach_web_record(title="foreign", summary="blocked", record_id=rid, as_of="")
    with binding_scope("reader", "example", True):
        assert await Record.get_by_id(rid)
        with raises(Unsupported):
            await Record.delete_by_ids([rid])
        with raises(Unsupported):
            await helper.persist_tool_return(*args)
    with binding_scope("reader", "example", True, writable=True):
        route = dict(actor_id="reader", adapter_id="example", bot_self_id="another", message_id="msg",
                     conversation_kind="direct")
        with private_command_reply(route):
            assert await Record.list_admin() == ([], 0)
            assert await AICogNode.get(CogKind.TOOL_OUTPUT, rid) is None
            with raises(Unsupported):
                await helper.persist_tool_return(*args)
        with raises(Unsupported):
            await asyncio.create_task(helper.persist_tool_return(*args))
        with raises(Unsupported):
            await helper.persist_tool_return("lookup", args[1], event(adapter="foreign"), "", "", "")
        with raises(Unsupported):
            await helper.persist_tool_return("lookup", args[1], None, "", "", "")
        with raises(Unsupported):
            helper.schedule_persist_tool_return(*args)
        with raises(Unsupported):
            await helper.persist_subagent_result("profile", args[1], None, "res")
        with patch.object(base, "client", object()), patch.object(base, "embedding_model", object()):
            with raises(Unsupported):
                await helper.persist_tool_return(*args)
            with raises(Unsupported):
                await store.search_tool_outputs("text", owner_user_id="reader")
            with raises(Unsupported):
                await store.ensure_tool_output_collection()
        assert not await Record.search(keyword="x" * 20)
        folder = workspace("root", "task")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "borrowed.md"
        path.write_text("keep", encoding="utf8")
        borrowed = Record(id="borrowed", task_id="task", root_task_id="root", owner_user_id="reader",
                          session_id="client", scope_key="", tool_name="borrow", date_str="", payload_path=str(path))
        await Record.batch_insert_data([borrowed])
        with raises(Unsupported):
            await Record.delete_by_ids([rid, "borrowed"])
        assert path.read_text(encoding="utf8") == "keep" and await Record.get_by_id(rid)
        await collision(args)


async def collision(args):
    from gsuid_core.ai_core.planning import tool_output_helper as helper, tool_output_store as store

    Record = store.AIToolOutputRecord
    card = await helper.persist_tool_return(*args)
    saved = await Record.get_by_id(card.id)
    path = Path(saved.payload_path)
    before = set(path.parent.iterdir())
    # Force a miss on only the optimistic lookup. SQLite's UNIQUE constraint,
    # the second read and cleanup of the failed insert are real.
    lookup = Record.get_by_hash
    attempts = 0

    async def miss_once(**fields):
        nonlocal attempts
        attempts += 1
        return None if attempts == 1 else await lookup(**fields)

    with patch.object(Record, "get_by_hash", miss_once):
        assert await helper.persist_tool_return(*args) == card
    assert attempts == 2 and set(path.parent.iterdir()) == before
    collision_id = SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=card.id[3:]))
    with patch.object(helper, "uuid", collision_id), raises(FileExistsError):
        await helper.persist_tool_return("different", *args[1:])
    assert path.read_text(encoding="utf8") == args[1]
    assert await Record.delete_by_ids([card.id]) == (1, [card.id])
    assert not path.exists()


async def exercise(side, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    if side == "native":
        sys.path.insert(0, str(root))
        async with reference() as folder:
            from gsuid_core.ai_core.cognition.nodes import AICogNode, AICogEdge, AICogAttachment
            from gsuid_core.ai_core.planning import tool_output_helper as helper
            from gsuid_core.ai_core.planning.models import AIAgentTask
            from gsuid_core.utils.database import base_models as db

            async with db.engine.begin() as conn:
                for model in (AICogNode, AICogEdge, AICogAttachment, AIAgentTask):
                    await conn.run_sync(model.__table__.create)
            with patch.object(helper, "ARTIFACT_ROOT", folder):
                report, _ = await observe(True)
            return report
    sys.path.insert(0, str(worker))
    from plugin_runtime import PluginRuntime
    from plugin_bindings import binding_scope
    from sayu_compat import install
    from service_settings import management_scope

    data = root / "data"
    install("OutputProbe", "", data, source_root=root)
    runtime = PluginRuntime(data)
    runtime.install(root, "OutputProbe")
    try:
        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()
            with binding_scope("reader", "example", True, writable=True):
                report, rid = await observe(False)
            await boundaries(rid)
        return report
    finally:
        await runtime.stop()


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
