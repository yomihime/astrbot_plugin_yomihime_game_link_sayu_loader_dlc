"""Compare native FTS5 reconciliation, artifact demotion and private store access."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
import sys
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.storage.orm_retention_contract import raises  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


@asynccontextmanager
async def reference():
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from gsuid_core.utils.database import base_models as db
    from gsuid_core.ai_core.planning import outputs_fts as fts
    from gsuid_core.ai_core.planning.models import AIAgentArtifact
    from gsuid_core.ai_core.planning.tool_output_store import AIToolOutputRecord

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    root = Path.cwd() / "artifacts"
    store = fts.OutputsFtsStore(Path.cwd() / "test.db")
    try:
        with (db.core_db.override_for_test(engine), patch.object(db, "engine", engine),
              patch.object(db, "async_maker", maker), patch.object(fts, "ARTIFACT_ROOT", root),
              patch.object(fts, "_DEFAULT_STORE", store)):
            async with engine.begin() as conn:
                for model in (AIAgentArtifact, AIToolOutputRecord):
                    await conn.run_sync(model.__table__.create)
            yield root
    finally:
        store.close()
        await engine.dispose()


async def observe(folder):
    from gsuid_core.ai_core.planning import outputs_fts as fts
    from gsuid_core.ai_core.planning.models import AIAgentArtifact as Artifact
    from gsuid_core.ai_core.planning.tool_output_store import AIToolOutputRecord as Record

    folder.mkdir(parents=True)
    path = folder / "file.md"
    path.write_text("かなレポート ＣＡＦÉ 안녕하세요", encoding="utf8")
    common = dict(root_task_id="root", task_id="task", created_at=datetime(2026, 2, 3))
    await Artifact.batch_insert_data([
        Artifact(id="doc", summary="文档", mime="text/plain", payload_path=str(path), **common),
        Artifact(id="old", summary="previous", mime="image/png", **common),
        Artifact(id="new", summary="current", mime="image/png", **common),
    ])
    await Record.batch_insert_data([
        Record(id="record", session_id="client", owner_user_id="reader", scope_key="",
               tool_name="lookup", payload_inline="核对收据", date_str="2026-02-03", **common),
    ])

    async def search(keyword, *, kind="artifact", body=True, **kw):
        return await fts.search_outputs_fts(kind=kind, keyword=keyword, include_body=body, **kw)

    store = fts.get_outputs_fts_store()
    first = await fts.reconcile_outputs_fts_from_sql()
    assert first == (4, 0) and store.status()["ready"], (first, store.status())
    report = dict(first=first, status=store.status(), text=await search("かな"),
                  meta=await search("かな", body=False), tool=await search("收据", kind="tool_output"),
                  korean=await search("안녕하세요"), normalized=await search("café"))
    assert report["text"]["doc_ids"] == ["doc"] and report["meta"]["total"] == 0
    assert report["tool"]["doc_ids"] == ["record"]
    assert await Artifact.demote_prior_image_outputs("task", "new") == 1
    assert (await search("previous", artifact_kind="draft"))["doc_ids"] == ["old"]
    assert (await search("previous", artifact_kind="output"))["total"] == 0
    assert await Artifact.demote_prior_image_outputs("task", "new") == 0
    await Artifact.update_data_by_data({"id": "doc"}, {"expires_at": datetime(2020, 1, 1)})
    assert await fts.reconcile_outputs_fts_from_sql() == (0, 0)
    assert (await search("かな"))["total"] == 0
    assert (await search("かな", include_expired=True))["doc_ids"] == ["doc"]
    await fts.sync_artifact_expires("doc", None)
    assert (await search("かな"))["total"] == 1
    await fts.sync_delete_docs("artifact", ["new"])
    assert (await search("current"))["total"] == 0
    await fts.sync_refresh_artifact_ids(["new", "missing"])
    assert (await search("current"))["doc_ids"] == ["new"]
    return report


async def boundaries(store, folder):
    from gsuid_core.ai_core.planning import outputs_fts as fts
    from gsuid_core.ai_core.planning.runtime import PlanRunContext
    from gsuid_core.ai_core.planning.workspace import put_artifact
    from plugin_bindings import binding_scope
    from target_transport import private_command_reply
    from port_errors import Unsupported

    query = dict(kind="artifact", keyword="previous", include_body=True)
    with raises(Unsupported):
        store.search(**query)
    with binding_scope("other", "example", True, writable=True):
        with raises(Unsupported):
            store.search(**query)
        with raises(Unsupported):
            await fts.sync_refresh_artifact_ids(["old"], store=store)
        with raises(Unsupported):
            fts.OutputsFtsStore(folder / "other.db")
        with raises(Unsupported):
            fts.read_safe_payload_text(payload_path=str(folder / "file.md"), payload_inline=None)
        assert (await fts.search_outputs_fts(**query))["total"] == 0
    with binding_scope("reader", "example", True, writable=False):
        assert store.search(**query)["doc_ids"] == ["old"]
        with raises(Unsupported):
            await fts.sync_delete_docs("artifact", ["old"])
        with raises(Unsupported):
            await fts.reconcile_outputs_fts_from_sql()
        with raises(Unsupported):
            await asyncio.create_task(fts.search_outputs_fts(**query))
        route = dict(actor_id="reader", adapter_id="example", bot_self_id="other", message_id="msg",
                     conversation_kind="direct")
        with private_command_reply(route):
            with raises(Unsupported):
                store.list_meta_state("artifact")
            assert await fts.search_outputs_fts(**query) is None
    with binding_scope("reader", "example", True, writable=True):
        await fts.shutdown_outputs_fts()
        assert (await fts.search_outputs_fts(**query))["doc_ids"] == ["old"]
        plan = PlanRunContext(task_id="adhoc", root_task_id="adhoc", owner_user_id="reader",
                              scope_key="user_global:reader")
        hot = await put_artifact(payload="现场新增", summary="hot", plan_ctx=plan)
        assert (await fts.search_outputs_fts(kind="artifact", keyword="现场", include_body=True))["doc_ids"] == [hot.id]
        assert await fts.reconcile_outputs_fts_from_sql() == (0, 0)


async def exercise(side, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    if side == "native":
        sys.path.insert(0, str(root))
        async with reference() as folder:
            return await observe(folder)
    sys.path.insert(0, str(worker))
    from plugin_ai.planning import workspace
    from plugin_runtime import PluginRuntime
    from plugin_bindings import binding_scope
    from sayu_compat import install
    from service_settings import management_scope

    data = root / "data"
    install("FtsProbe", "", data, source_root=root)
    runtime = PluginRuntime(data)
    runtime.install(root, "FtsProbe")
    try:
        from gsuid_core.ai_core.planning import outputs_fts as fts
        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()
            with binding_scope("reader", "example", True, writable=True):
                folder = workspace("root", "task")
                result = await observe(folder)
                store = fts.get_outputs_fts_store()
            await boundaries(store, folder)
    finally:
        await runtime.stop()
    from port_errors import Unsupported

    with binding_scope("reader", "example", True, writable=True), raises(Unsupported):
        store.status()
    return result


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
