"""Offline differential checks for private per-user timeline, preferences and scoped deletion."""

import argparse
import ast
import asyncio
from contextlib import asynccontextmanager, chdir, closing
from datetime import datetime, timedelta
from itertools import count
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402

SCOPE = "user_global:101"
START = datetime(2025, 1, 1, 12)


def probes(script="tests/contracts/ai/ai_timeline_contract.py"):
    clear = "clear_memories_for_scope_async clear_group_memories clear_user_global_memories"
    tools = "search_turns read_session recall_session"
    return (
        ("ai_core.memory", script, clear),
        ("ai_core.memory.database.clear_ops", script, clear),
        ("ai_core.memory.database", script, "AIMemPreference"),
        ("ai_core.memory.database.preference", script, (
            "AIMemPreference AIMemPreference.upsert AIMemPreference.get_active AIMemPreference.count_active "
            "AIMemPreference.touch_applied AIMemPreference.delete_by_scope_keys"
        )),
        ("ai_core.memory.database.models", script, (
            "AIMemEpisode.create_episode AIMemEpisode.create_episodes_bulk AIMemEpisode.get_session "
            "AIMemEpisode.search_by_tokens"
        )),
        ("ai_core.memory.database.session_split", script, (
            "SessionCursor SessionAssignment continue_session NullAssignment plan_null_session_backfill "
            "naive_utc group_rows_by_gap"
        )),
        ("ai_core.buildin_tools", script, "read_life_journal " + tools),
        ("ai_core.buildin_tools.memory_timeline", script, tools),
        ("ai_core.buildin_tools.life_journal", script, "read_life_journal"),
        ("ai_core.turn_pipeline", script, "parse_clock_at turn_clock_naive_utc"),
    )


@asynccontextmanager
async def oracle():
    """Use original SQL and tool bodies. Observe external index handoffs without starting those services."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.orm import registry
    from sqlmodel import SQLModel
    from sayu_build.ai.identity import source as identity_source
    from sayu_build.ai.timeline import source
    from gsuid_core import pool
    from gsuid_core.ai_core.journal import storage
    from gsuid_core.ai_core.memory import privacy
    from gsuid_core.utils.database import base_models as base
    from plugin_ai.cognition import resolve_user_group_scopes

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    tables = registry()

    class Model(SQLModel, registry=tables):
        pass

    def transaction(fn):
        async def wrapped(cls, *args, **kwargs):
            async with maker.begin() as session:
                return await fn(cls, session, *args, **kwargs)
        return wrapped

    def load(name):
        path = name.replace(".", "/") + ".py"
        module = ModuleType("gsuid_core.ai_core." + name)
        module.__package__ = module.__name__.rpartition(".")[0]
        sys.modules[module.__name__] = module
        tree = ast.parse((identity_source if name == "memory.database.models" else source)(path))
        if name in ("memory.database.models", "memory.database.preference"):
            for node in tree.body:
                if isinstance(node, ast.ImportFrom) and node.module == "sqlmodel":
                    node.names = [a for a in node.names if a.name != "SQLModel"]
            module.SQLModel = Model
        if name == "turn_pipeline":
            tree.body = [n for n in tree.body if getattr(n, "name", "") in ("parse_clock_at", "turn_clock_naive_utc")
                         or isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "_CLOCK_AT_RE"]
            tree.body[:0] = ast.parse("import re\nfrom datetime import datetime, timezone\nfrom typing import Mapping").body
        if name.startswith("buildin_tools."):
            for node in tree.body:
                if isinstance(node, ast.AsyncFunctionDef):
                    node.decorator_list.clear()
        exec(compile(tree, path, "exec"), vars(module))
        return module

    calls = []

    def observe(method):
        async def record(*args, **kwargs):
            calls.append(method)
        return record

    try:
        with (patch.dict(sys.modules), patch.object(base, "async_maker", maker),
              patch.object(base, "with_session", transaction), patch.object(base, "with_read_session", transaction),
              patch.object(base, "_db_type", "sqlite", create=True), patch.object(pool, "to_thread", storage.to_thread),
              patch.object(privacy, "resolve_user_group_scopes", resolve_user_group_scopes, create=True)):
            for suffix, names in (
                ("vector.ops", ["upsert_episode_vector", "upsert_episode_vectors_batch"]),
                ("database.fts", ["index_episode", "index_episodes", "delete_episode_ids"]),
            ):
                module = ModuleType("gsuid_core.ai_core.memory." + suffix)
                for name in names:
                    setattr(module, name, observe(name))
                sys.modules[module.__name__] = module
            gate = ModuleType("gsuid_core.utils.database.write_gate")
            gate.sqlite_write_gate = asyncio.Lock()
            sys.modules[gate.__name__] = gate
            split = load("memory.database.session_split")
            models = load("memory.database.models")
            preference = load("memory.database.preference")
            clear = load("memory.database.clear_ops")
            clear._delete_qdrant_by_scope_keys = observe("external_delete")
            async with engine.begin() as conn:
                await conn.run_sync(tables.metadata.create_all)
            yield SimpleNamespace(models=models, split=split, preference=preference.AIMemPreference, clear=clear, memory=clear,
                                  clock=load("turn_pipeline"), tools=load("buildin_tools.memory_timeline"),
                                  journal=load("buildin_tools.life_journal"))
            assert {"index_episode", "index_episodes", "delete_episode_ids", "upsert_episode_vector",
                    "upsert_episode_vectors_batch", "external_delete"}.issubset(calls)
    finally:
        await engine.dispose()


def route(group="room"):
    return dict(actor_id="101", adapter_id="a", message_id="event", bot_self_id="bot", group_id=group,
                group_role="member" if group else None, conversation_kind="group" if group else "direct")


def context(actor="101"):
    from gsuid_core.models import Event

    ev = Event(bot_id="a", user_id=actor, bot_self_id="bot", WS_BOT_ID="ws", real_bot_id="a",
               user_type="direct", msg_id="event")
    return SimpleNamespace(deps=SimpleNamespace(ev=ev, bot=None, extra={"persona_name": "pilot"}))


async def cases(api):
    from dataclasses import astuple
    from contracts.storage.orm_retention_contract import raises
    from target_transport import command_reply

    pref, episode = api.preference, api.models.AIMemEpisode
    tools, memory, ctx = api.tools, api.memory, context()
    output = {"clock": [api.clock.parse_clock_at(raw) for raw in ("", "2025-01-32", "2025/1/1 (Wed) 12:00")]}
    pairs = [(str(index), START + timedelta(seconds=second)) for index, second in enumerate((0, 10, 21, 42))]
    output["split"] = api.split.group_rows_by_gap(list(reversed(pairs)), 10)
    assert [len(group) for group in output["split"]] == [2, 1, 1]
    backfill = [(key, at, "saved" if key == "0" else None, 0) for key, at in pairs]
    assigned = api.split.plan_null_session_backfill(backfill, 10, iter(["a", "b", "c"]).__next__)
    output["backfill"] = [astuple(item) for item in assigned]
    assert all(item.episode_id != "0" for item in assigned)
    output["journal"] = await api.journal.read_life_journal(ctx)
    assert "Private note" in output["journal"]
    rid, created = await pref.upsert(SCOPE, "101", "general", "Read Books", "do", False)
    assert created and await pref.upsert(SCOPE, "101", "general", "readbooks", "do", True) == (rid, False)
    await pref.touch_applied([rid])
    item, = await pref.get_active([SCOPE], ["general"])
    output["rule"] = (item.mention_count, item.is_correction, item.last_applied_at is not None)
    assert output["rule"] == (2, True, True)
    assert (await pref.upsert(SCOPE, "101", "general", "read books", "dont", True))[1]
    item, = await pref.get_active([SCOPE])
    assert item.polarity == "dont" and item.id != rid
    assert await pref.count_active([SCOPE]) == 1

    seq = count(1)
    with patch.object(api.models, "uuid", SimpleNamespace(uuid4=lambda: f"{next(seq):08x}-0000-4000-8000-010101010101")):
        first = await episode.create_episode(SCOPE, "101: Timeline Item", ["101"], START)
        items = [dict(valid_at=START + timedelta(minutes=i), content=text, speaker_ids=["101"])
                 for i, text in ((3, "101: Later Item"), (1, "101: Second Item " + "x" * 180), (2, "assistant: hidden"))]
        assert await episode.create_episodes_bulk(SCOPE, items, vector_chunk=2) == 3
        late = await episode.create_episode(SCOPE, "101: New day", ["101"], START + timedelta(days=2))
    sid = first.session_id
    assert sid and sid != late.session_id
    output["rows"] = [(r.content, r.turn_index) for r in await episode.get_session(sid)]
    assert len(output["rows"]) == 4
    output["search"] = await tools.search_turns(ctx, ["Item"], sid, "2025-01-01", "2025-01-02")
    assert "Timeline Item" in output["search"]
    output["read"] = await tools.read_session(ctx, sid, around="#" + first.id[:8], radius=1)
    output["recall"] = await tools.recall_session(ctx, sid)
    assert "Later Item" in output["recall"] and "hidden" not in output["read"]
    ctx.deps.extra["turn_clock"] = "2025-01-01T12:02:00Z"
    output["cutoff"] = await tools.read_session(ctx, sid)
    assert "Later Item" not in output["cutoff"]
    output["preview"] = await memory.clear_user_global_memories("101", dry_run=True)
    assert output["preview"]["data"]["deleted_episodes"] == 5
    original = api.clear._delete_db_by_scope_keys

    async def rollback(*args):
        await original(*args)
        raise RuntimeError("synthetic rollback")

    with patch.object(api.clear, "_delete_db_by_scope_keys", rollback):
        assert (await memory.clear_memories_for_scope_async(SCOPE))["status"] == 1
    assert len(await episode.get_session(sid)) == 4 and await pref.count_active() == 1
    output["deleted"] = await memory.clear_user_global_memories("101")
    assert output["deleted"]["status"] == 0 and not await episode.get_session(sid)
    assert await pref.count_active() == 0
    with raises(ValueError):
        await episode.create_episodes_bulk(SCOPE, items, vector_chunk=0)
    assert len(await episode.search_by_tokens(SCOPE, ["Item"])) == 2
    assert (await memory.clear_user_global_memories("101"))["status"] == 0
    # Synthetic direct module invocation. Actual group delivery is tested separately.
    with command_reply(route(), ordered=True):
        for key in ("group:room", "user_in_group:101@room"):
            await episode.create_episode(key, "101: group item", ["101"], START)
            await pref.upsert(key, "101", "general", "group note", "do", False)
        output["room"] = await memory.clear_group_memories("room", False, dry_run=True)
        output["room_deleted"] = await memory.clear_group_memories("room")
        assert output["room_deleted"]["data"]["deleted_episodes"] == 2
        assert await pref.count_active() == 0
    await pref.upsert(SCOPE, "101", "general", "new rule", "do", False)
    assert await pref.delete_by_scope_keys([SCOPE]) == 1
    return output


async def legacy(api, runtime):
    """Only the first granted write may add new AI tables to an existing owner file."""
    from sqlalchemy import create_engine
    from sqlalchemy.engine import URL
    from contracts.storage.orm_retention_contract import raises
    from plugin_bindings import binding_scope

    def tables(path):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    episode = api.models.AIMemEpisode
    paths = [runtime.orm.partition_path("ai-identity", ("a", actor)) for actor in ("legacy", "sibling")]
    for path in paths:
        engine = create_engine(URL.create("sqlite", database=str(path)))
        try:
            with engine.begin() as conn:
                episode.__table__.create(conn)
                conn.execute(episode.__table__.insert(), dict(
                    id="old", scope_key="user_global:legacy", content="Retained", speaker_ids=["legacy"],
                    valid_at=START, created_at=START, qdrant_id="old", session_id="session", turn_index=0,
                ))
        finally:
            engine.dispose()
    with binding_scope("legacy", "a", True):
        assert (await episode.get_session("session"))[0].content == "Retained"
    assert tables(paths[0]) == tables(paths[1]) == {"aimemepisode"}
    create_tables = runtime.orm.create_partition_tables

    def abort(*args):
        create_tables(*args)
        raise RuntimeError("interrupted private schema upgrade")

    with binding_scope("legacy", "a", True, preferences=True):
        with patch.object(runtime.orm, "create_partition_tables", abort), raises(RuntimeError):
            await api.preference.upsert("user_global:legacy", "legacy", "general", "interrupted", "do", False)
        assert tables(paths[0]) == {"aimemepisode"}
        await api.preference.upsert("user_global:legacy", "legacy", "general", "new", "do", False)
        assert (await episode.get_session("session"))[0].content == "Retained"
        assert await api.preference.count_active() == 1
    assert "aimempreference" in tables(paths[0]) and tables(paths[1]) == {"aimemepisode"}


async def boundaries(api):
    from contracts.storage.orm_retention_contract import raises
    from plugin_bindings import binding_scope
    from port_errors import Unsupported
    from sayu_api.delivery import delivery_scope
    from target_transport import command_reply

    pref, memory = api.preference, api.memory
    profile = SimpleNamespace(OWNER_WRITES=("account",))
    public = dict(event=route(), private_image=False, public_command=True, ordered_reply=True, capability_id="query")
    with delivery_scope(profile, public):
        with raises(Unsupported):
            await memory.clear_group_memories("room")
        with raises(Unsupported):
            await pref.count_active()
    private = dict(event=route(None), private_image=True, owner_action=True, ordered_reply=True, capability_id="account")
    with delivery_scope(profile, private):
        await pref.upsert(SCOPE, "101", "general", "Retain", "do", False)
        assert await pref.count_active() == 1
        with raises(Unsupported):
            await asyncio.create_task(memory.clear_user_global_memories("101"))
        with raises(Unsupported):
            await memory.clear_user_global_memories("102")
        with raises(Unsupported):
            await memory.clear_memories_for_scope_async(scope_pattern="user_global:")
        with raises(Unsupported):
            await pref.upsert(SCOPE, "102", "general", "other", "do", False)
        with raises(Unsupported):
            await api.models.AIMemEpisode.create_episode("user_global:102", "bad", [], START)
        with raises(Unsupported):
            await api.journal.read_life_journal(context("102"))
        with raises(Unsupported):
            await api.tools.search_turns(context("102"), ["Item"])
    with binding_scope("101", "a", True):
        assert (await memory.clear_user_global_memories("101", dry_run=True))["status"] == 0
        with raises(Unsupported):
            await memory.clear_user_global_memories("101")
        with raises(Unsupported):
            await pref.delete_by_scope_keys([SCOPE])
    for actor, adapter in (("102", "a"), ("101", "b")):
        with binding_scope(actor, adapter, True, preferences=True):
            assert not await pref.count_active()
            assert (await memory.clear_user_global_memories(actor))["status"] == 0
    # Native prefix matching alone would also delete room2.
    with binding_scope("101", "a", True, preferences=True):
        with command_reply(route("room2"), ordered=True):
            item = await api.models.AIMemEpisode.create_episode("group:room2", "keep", ["101"], START)
        with command_reply(route(), ordered=True):
            with raises(Unsupported):
                await memory.clear_group_memories("room2")
            assert (await memory.clear_group_memories("room"))["data"]["affected_scope_keys"] == []
        with command_reply(route("room2"), ordered=True):
            assert await api.models.AIMemEpisode.get_session(item.session_id)
        assert await pref.count_active() == 1


async def run(worker, root, loader_only):
    sys.addaudithook(offline)
    sys.path.insert(0, str(worker))
    from contracts.storage.orm_retention_contract import raises
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from sayu_compat import install
    from service_settings import management_scope
    from sqlmodel import SQLModel

    data = root / "data"
    previous = None
    for reopen in (False, True):
        install("probe", "", data, source_root=root)
        runtime = PluginRuntime(data)
        runtime.install(root, "probe")
        try:
            from gsuid_core.ai_core import buildin_tools, journal, memory, turn_pipeline
            from gsuid_core.ai_core.memory.database import AIMemPreference, clear_ops, models, session_split

            assert "aimempreference" not in SQLModel.metadata.tables
            with management_scope(writable=True):
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
            api = SimpleNamespace(models=models, split=session_split, preference=AIMemPreference, memory=memory, clear=clear_ops,
                                  journal=buildin_tools, tools=buildin_tools, clock=turn_pipeline)
            with binding_scope("101", "a", True, preferences=True):
                if reopen:
                    with raises(Unsupported):
                        await previous.preference.count_active()
                    with raises(Unsupported):
                        await previous.clear.clear_user_global_memories("101")
                    with raises(Unsupported):
                        await previous.memory.clear_user_global_memories("101")
                    assert (await AIMemPreference.get_active([SCOPE]))[0].preference_rule == "Retain"
                    continue
                entry = journal.JournalEntry(1735740000, "2025-01-01", "12:00", "Note", "Private note")
                await journal.record_journal_entry(entry, target_personas=["pilot"])
                expected = None
                if not loader_only:
                    async with oracle() as original:
                        expected = await cases(original)
                actual = await cases(api)
                if expected is not None:
                    for key, value in expected.items():
                        assert actual[key] == value, (key, actual[key], value)
            await boundaries(api)
            await legacy(api, runtime)
            previous = api
        finally:
            await runtime.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--loader-only", action="store_true")
    args = parser.parse_args()
    archive = args.worker.resolve()
    args.work.mkdir(parents=True, exist_ok=True)
    with (tempfile.TemporaryDirectory(dir=args.work.resolve()) as folder, chdir(folder),
          patch.object(tempfile, "tempdir", folder)):
        asyncio.run(run(archive, Path(folder), args.loader_only))
    print("Passed private timeline, preference and scoped deletion checks",
          "(worker only)" if args.loader_only else "(including native comparison)")
