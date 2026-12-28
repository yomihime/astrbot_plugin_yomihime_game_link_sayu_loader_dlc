"""Compare pinned AI storage with the packaged worker without starting AI or Core."""

import argparse
import ast
import asyncio
from contextlib import chdir
import json
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch
from weakref import ref

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import registry
from sqlmodel import SQLModel

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from sayu_build.ai.store import source  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402
from contracts.storage.orm_retention_contract import raises  # noqa: E402


def context(actor="101"):
    event = SimpleNamespace(user_id=actor, bot_id="a", group_id=None)
    return SimpleNamespace(deps=SimpleNamespace(ev=event))


async def state_cases(store, tools, records):
    ctx = context()
    assert await store.state_set_value("global", "v", 1) == 1
    assert await store.state_set_value("global", "v", 2) == 2
    assert await store.state_mutate("global", "v", lambda v: v + 1) == 3
    with raises(ZeroDivisionError):
        await store.state_mutate("global", "v", lambda v: v / 0)
    assert await store.state_get_value("global", "v") == 3
    assert await store.state_list_scopes_with_key("v", "g") == ["global"]
    await store.state_set_value("global", "expired", 4, ttl_days=-1)
    assert await store.state_get_value("global", "expired") is None
    replies = [
        await tools.state_set(ctx, "test", '{"field":42}'),
        await tools.state_get(ctx, "test"),
        await tools.state_append(ctx, "items", "1"),
        await tools.state_append(ctx, "items", "2", max_length=1),
        await tools.state_get(ctx, "items"),
        await tools.state_list(ctx),
        await tools.state_delete(ctx, "test"),
        await tools.state_get(ctx, "test"),
        await tools.state_set(ctx, "record:book", "42"),
    ]
    assert json.loads(replies[1]) == {"field": 42} and json.loads(replies[4]) == [2]
    assert await records.record_put(ctx, "book", '{"n":2}', "one") == "ok rid=one"
    replies.append(await records.record_update(ctx, "book", "one", '{"n":3}'))
    replies.append(await records.record_get(ctx, "book", "one"))
    replies.append(await records.record_list(ctx, "book", where_field="n", where_value="3"))
    extra = await records.record_append(ctx, "book", '{"n":4}')
    assert extra.startswith("ok rid=")
    summary = json.loads(await records.record_summary(ctx, "book", "n"))
    assert summary["count"] == 2 and summary["sum"] == 7
    await records.record_delete(ctx, "book", extra.split("=")[1])
    replies.append(await records.record_summary(ctx, "book", "n"))
    return replies


async def task_cases(task, maker=None):
    rows = [task(task_id=name, task_prompt="probe", user_id="101", bot_id="a", persona_name="main",
                 group_id="room") for name in ("one", "two")]
    if maker:
        async with maker.begin() as session:
            session.add_all(rows)
    else:
        await task.batch_insert_data(rows)
    assert (await task.get_by_task_id("one")).status == "pending"
    await task.set_status("one", "paused")
    await task.set_status("two", "cancelled")
    by_group = await task.list_live_by_group("room")
    by_persona = await task.list_live_by_persona("main")
    assert [t.task_id for t in by_group] == [t.task_id for t in by_persona] == ["one"]
    return [(t.task_id, t.status, t.max_executions, t.task_type) for t in by_persona]


async def statistics_cases(manager):
    model = "minimax-m3.1-flash"
    manager.record_latency(0.3)
    manager.record_hourly_performance("probe", model, 25, 30, 1000, 500)
    manager.record_activity("room", "101", 1, 3)
    manager.record_memory_observation(15)
    manager.record_heartbeat_decision("room", True)
    manager.record_rag_hit("1", "probe")
    manager.record_rag_miss()
    manager.record_token_usage(model, "probe", 1000, 500)
    assert await manager.persist_all_stats()
    summary = manager.get_summary()
    assert summary["token_usage"]["total_cost"] == 0.00045
    day = summary["date"]
    ranges = [
        await manager.get_summary_by_date(day),
        await manager.get_hourly_performance_by_range(day, day),
        await manager.get_token_usage_by_range(day, day),
        await manager.get_active_users_by_range(day, day),
        await manager.get_heartbeat_groups_by_range(day, day),
    ]
    assert all(ranges)
    return summary, ranges


async def oracle():
    """Run upstream algorithms against isolated, disposable in-memory tables."""
    from gsuid_core.utils.database import base_models as base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    tables = registry()

    def transaction(fn):
        async def call(cls, *args, **kwargs):
            async with maker.begin() as session:
                return await fn(cls, session, *args, **kwargs)
        return call

    def load(name, parent=None):
        path = name.replace(".", "/") + ".py"
        module = ModuleType("_oracle." + name)
        module.__package__ = module.__name__.rpartition(".")[0]
        sys.modules[module.__name__] = module
        tree = ast.parse(source(path))
        if parent:
            class Model(parent, registry=tables):
                pass

            if parent is base.BaseIDModel:
                # The native manager also uses the inherited batch UPSERT.
                Model._upsert_chunk = classmethod(transaction(parent._upsert_chunk.__wrapped__))
            module.Model = Model
            module.with_session = module.with_read_session = transaction
        for node in tuple(tree.body):
            if getattr(node, "name", "") == "flush_ai_statistics_and_budget":
                tree.body = tree.body[:tree.body.index(node)]
                break
            if isinstance(node, ast.ImportFrom):
                if node.module == "gsuid_core.utils.database.base_models":
                    tree.body.remove(node)
                if node.module == "gsuid_core.ai_core.statistics.models":
                    node.module = "_oracle.statistics.models"
            if isinstance(node, ast.ClassDef) and parent and node.keywords:
                node.bases = [ast.Name("Model", ast.Load())]
            if isinstance(node, ast.AsyncFunctionDef) and name.endswith("tools"):
                node.decorator_list.clear()
        exec(compile(ast.fix_missing_locations(tree), path, "exec"), vars(module))
        return module

    try:
        with patch.dict(sys.modules), patch.object(base, "engine", engine), patch.object(base, "async_maker", maker):
            load("state_store.models", SQLModel)
            store = load("state_store.store")
            tools = load("state_store.tools")
            records = load("state_store.record_tools")
            records._remember_record = AsyncMock()  # Do not send synthetic records to a cognition service.
            task = load("scheduled_task.models", base.BaseBotIDModel).AIScheduledTask
            load("statistics.models", base.BaseIDModel)
            load("statistics.price")
            load("statistics.dataclass_models")
            manager = load("statistics.manager").statistics_manager
            async with engine.begin() as conn:
                await conn.run_sync(tables.metadata.create_all)
            return (await state_cases(store, tools, records), await task_cases(task, maker),
                    await statistics_cases(manager))
    finally:
        await engine.dispose()


async def run(worker, root, loader_only):
    sys.addaudithook(offline)
    sys.path.insert(0, str(worker))
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from sayu_api.delivery import delivery_scope
    from sayu_compat import install
    from service_settings import management_scope

    data = root / "data"
    stale = None
    for reopen in (False, True):
        install("probe", "", data, source_root=root)
        runtime = PluginRuntime(data)
        runtime.install(root, "probe")
        try:
            from gsuid_core.ai_core import buildin_tools, state_store
            from gsuid_core.ai_core.scheduled_task import AIScheduledTask as task
            from gsuid_core.ai_core.statistics import statistics_manager as manager
            from gsuid_core.ai_core.statistics.manager import _private_counters

            with management_scope(writable=True):
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
            manager.record_memory_observation(3)
            anonymous = ref(manager._bot_state)
            with raises(Unsupported):
                _private_counters.clear()
            assert manager.get_summary()["memory"]["observations"] == 3
            with raises(Unsupported):
                await manager.persist_all_stats()
            with raises(Unsupported):
                await state_store.state_set_value("global", "v", 1)
            request = {
                "event": {"actor_id": "101", "adapter_id": "a", "conversation_kind": "direct"},
                "capability_id": "account", "private_image": True, "owner_action": True,
            }
            profile = SimpleNamespace(OWNER_WRITES=("account",))
            with delivery_scope(profile, dict(request, owner_action=False)), raises(Unsupported):
                await state_store.state_get_value("global", "v")
            with delivery_scope(profile, request):
                if reopen:
                    stale_read, stale_task, stale_manager = stale
                    with raises(Unsupported):
                        await stale_read("global", "v")
                    with raises(Unsupported):
                        await stale_task.get_by_task_id("one")
                    with raises(Unsupported):
                        stale_manager.get_summary()
                    assert await state_store.state_get_value("global", "v") == 3
                    assert (await task.get_by_task_id("one")).status == "paused"
                    assert await manager.load_today_data_from_db()
                    summary = manager.get_summary()
                    assert summary["memory"]["observations"] == 15
                    assert summary["token_usage"]["total_input_tokens"] == 1000
                    continue
                expected = None if loader_only else await oracle()
                actual = (await state_cases(state_store, buildin_tools, buildin_tools),
                          await task_cases(task), await statistics_cases(manager))
                if expected is not None:
                    for result, native in zip(actual, expected, strict=True):
                        assert result == native, (result, native)
                with raises(Unsupported):
                    await buildin_tools.state_get(context("202"), "items")
                with raises(Unsupported):
                    await asyncio.create_task(state_store.state_get_value("global", "v"))
                with raises(Unsupported):
                    await task.batch_insert_data([task(task_id="bad", user_id="202", bot_id="a", task_prompt="x")])
                with raises(Unsupported):
                    await task.update_data_by_data({"task_id": "one"}, {"bot_id": "b"})
                await state_store.state_set_value("global", "late", 1, ttl_days=-1)
                stale = state_store.state_get_value, task, manager
            for actor, adapter in (("101", "b"), ("202", "a")):
                with binding_scope(actor, adapter, True, writable=True):
                    assert await state_store.state_get_value("global", "v") is None
                    assert await task.get_by_task_id("one") is None
                    assert await manager.load_today_data_from_db()
                    assert manager.get_summary()["memory"]["observations"] == 0
                    await state_store.state_set_value("global", "v", -1)
            with binding_scope("101", "a", True):
                assert await state_store.state_get_value("global", "v") == 3
                assert await state_store.state_get_value("global", "late") is None
                with raises(Unsupported):
                    await state_store.state_set_value("global", "v", -1)
                with raises(Unsupported):
                    await manager.persist_all_stats()
                with raises(Unsupported):
                    await task.set_status("one", "cancelled")
            with binding_scope("101", "a", True, subscription_target=object()):
                with raises(Unsupported):
                    await state_store.state_get_value("global", "v")
                with raises(Unsupported):
                    await manager.load_today_data_from_db()
                with raises(Unsupported):
                    await task.get_by_task_id("one")

            async def increment():
                with binding_scope("101", "a", True, writable=True):
                    return await state_store.state_mutate("global", "count", lambda n: (n or 0) + 1)

            assert sorted(await asyncio.gather(*(increment() for _ in range(4)))) == [1, 2, 3, 4]
        finally:
            await runtime.stop()
        assert anonymous() is None and not runtime.ai._private_models


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", required=True, type=Path)
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--loader-only", action="store_true")
    args = parser.parse_args()
    archive = args.worker.resolve()
    args.work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.work.resolve()) as folder, chdir(folder):
        asyncio.run(run(archive, Path(folder), args.loader_only))
    print("Passed AI state, records, scheduled rows, statistics and isolation",
          "(worker only)" if args.loader_only else "(including native comparison)")
