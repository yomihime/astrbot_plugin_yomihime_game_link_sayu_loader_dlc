"""Compare pinned episode FTS5, lexical recall and private transaction boundaries offline."""

import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta
from itertools import count
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


SCOPE = "user_global:101"
WHEN = datetime(2025, 2, 1, 12)
WHO = dict(user_id="101", group_id=None)


def probes(script="tests/contracts/ai/ai_lexical_contract.py"):
    return (
        ("ai_core.memory.database.fts", script, (
            "fts_supported ensure_fts_table index_episode index_episodes delete_episode_ids match_episode_ids"
        )),
        ("ai_core.memory.retrieval.lexical", script, (
            "extra_tokens_from_hits memory_scope_key turn_near_seed expand_topic_session_turns lexical_search_episodes "
            "attribute_pin_episodes episodes_in_time_window user_episodes_chrono_sample spread_topic_episodes "
            "compact_event_lines build_fact_sweep expand_lexical_recall"
        )),
    )


async def episodes(maker):
    from gsuid_core.ai_core.memory.database import AIMemEpisode, fts, models
    from gsuid_core.ai_core.memory.retrieval.route_helpers import _fts_episodes

    assert fts.fts_supported()
    seq = count(1)
    items = [(2, "101: A maple garden near Kyoto."), (3, "assistant: Violet paid 13 coins."),
             (1440, "101: Violet paid 24 coins in Osaka."), (2880, "101: Violet paid 30 coins in Tokyo.")]
    with patch.object(models, "uuid", SimpleNamespace(uuid4=lambda: UUID(int=next(seq)))):
        first = await AIMemEpisode.create_episode(SCOPE, "101: Violet paid 12 coins. Journey 北京旅行", ["101"], WHEN)
        assert await AIMemEpisode.create_episodes_bulk(SCOPE, [
            dict(content=body, speaker_ids=["101"], valid_at=WHEN + timedelta(minutes=i)) for i, body in items
        ]) == len(items)

    async def match(*tokens):
        return await fts.match_episode_ids([SCOPE], list(tokens), 8)

    # No LIKE match for the plural or the OR query. Both require a real index.
    output = dict(plural=await match("journeys"), cjk=await match("京旅", "absent"),
                  rank=await match("Violet", "Osaka"), phrase=await match("maple garden"),
                  escaped=await match('""'), missing=await match("unavailable"),
                  route=await _fts_episodes("journeys", [SCOPE], 8))
    assert output["plural"] == output["cjk"] == [first.id], output
    assert output["route"][0]["id"] == first.id and len(output["rank"]) == 4
    async with maker() as sql:
        await fts.ensure_fts_table(sql)
        await fts.delete_episode_ids(sql, [first.id])
        await sql.rollback()
    assert await match("journeys") == [first.id]
    async with maker() as sql:
        await fts.delete_episode_ids(sql, [first.id])
        await sql.commit()
    assert not await match("journeys") and await match("Journey") == [first.id]
    async with maker() as sql:
        await fts.index_episodes(sql, [first])
        await fts.index_episode(sql, first)
        await sql.commit()
    assert await match("journeys") == [first.id]
    return output


async def recall():
    from gsuid_core.ai_core.memory.retrieval import lexical as api

    assert api.memory_scope_key(**WHO) == SCOPE and api.memory_scope_key("101", "room") == "group:room"
    assert api.turn_near_seed(None, 11) and not api.turn_near_seed(1, 17)
    hits = await api.lexical_search_episodes("Violet", hits=[], user_only=True, **WHO)
    assert len(hits) == 3 and "Journey" in hits[0]["content"], hits
    report = dict(hits=hits, names=api.extra_tokens_from_hits(hits, "Violet"),
                  compact=api.compact_event_lines([("2025-02-01", "Violet paid 12 coins.")] * 2, collapse_names=True))
    report["turns"] = await api.expand_topic_session_turns(hits[:1], "Violet")
    assert any("maple" in ep["content"] for ep in report["turns"]), report["turns"]
    report["window"] = await api.episodes_in_time_window(start=WHEN, end=WHEN + timedelta(days=2), **WHO)
    report["chrono"] = await api.user_episodes_chrono_sample(**WHO)
    report["spread"] = await api.spread_topic_episodes("Violet", **WHO)
    report["pins"] = await api.attribute_pin_episodes("Violet", memory_intent="version_diff", **WHO)
    report["sheet"] = await api.build_fact_sweep("Violet", window=None, **WHO)
    assert all(report[key] for key in ("window", "chrono", "spread", "pins", "sheet")), report
    for intent in ("point_latest", "version_diff", "timeline_order"):
        reserved = []
        result = await api.expand_lexical_recall([], query="Violet", clock=WHEN, reserved=reserved,
                                                 memory_intent=intent, dm_group_scopes=(), **WHO)
        assert result and (intent != "version_diff" or reserved)
        report[intent] = (result, reserved)
    return report


async def batch(maker):
    """Cross both the 100-row insertion and 400-ID deletion boundaries."""
    from gsuid_core.ai_core.memory.database import AIMemEpisode, fts

    rows = [AIMemEpisode(id=str(UUID(int=i)), scope_key=SCOPE, content=f"101: Archive {i}", speaker_ids=["101"],
                         valid_at=WHEN, created_at=WHEN, qdrant_id=str(UUID(int=i))) for i in range(1000, 1401)]
    async with maker() as sql:
        sql.add_all(rows)
        await fts.index_episodes(sql, rows)
        await sql.commit()
    ids = await fts.match_episode_ids([SCOPE], ["archives"], 500)
    assert set(ids) == {row.id for row in rows} and len(ids) == 401
    async with maker() as sql:
        await fts.delete_episode_ids(sql, ids)
        await sql.commit()
    assert not await fts.match_episode_ids([SCOPE], ["archives"], 500)
    return len(ids)


async def boundaries(runtime):
    from contracts.ai.ai_timeline_contract import route
    from gsuid_core.ai_core.memory import clear_group_memories
    from gsuid_core.ai_core.memory.database import AIMemEpisode, fts
    from gsuid_core.ai_core.memory.retrieval import lexical
    from contracts.storage.orm_retention_contract import raises
    from plugin_ai.identity import identity_session
    from plugin_bindings import binding_scope
    from port_errors import Unsupported
    from sqlalchemy import text
    from target_transport import command_reply

    async def match(key=SCOPE):
        return await fts.match_episode_ids([key], ["journeys"], 5)

    with raises(Unsupported):
        await match()
    for actor, adapter in (("102", "a"), ("101", "b")):
        path = runtime.orm.partition_path("ai-identity", (adapter, actor))
        with binding_scope(actor, adapter, True):
            assert not await match("user_global:" + actor)
        assert not path.exists()
    with binding_scope("101", "a", True):
        eid, = await match()
        with raises(Unsupported):
            await asyncio.create_task(match())
        with raises(Unsupported):
            await match("user_global:102")
        with raises(Unsupported):
            await lexical.lexical_search_episodes("Violet", user_id="102", group_id=None, hits=[])
        with raises(Unsupported):
            await lexical.expand_lexical_recall([], query="Violet", dm_group_scopes=["group:room"], **WHO)
        async with identity_session() as sql:
            with raises(Unsupported):
                await fts.ensure_fts_table(sql)
            with raises(Unsupported):
                await fts.delete_episode_ids(sql, [eid])
    with binding_scope("101", "a", True, preferences=True):
        with command_reply(route(), ordered=True):
            foreign = await AIMemEpisode.create_episode("group:room", "101: Violet Journey", ["101"], WHEN)
            assert await match("group:room") == [foreign.id]
            with raises(Unsupported):
                await match()
        with raises(Unsupported):
            await lexical.expand_topic_session_turns([dict(id=foreign.id, content="Violet")], "Violet")
        with raises(Unsupported):
            await lexical.expand_topic_session_turns([dict(session_id=foreign.session_id, content="Violet")], "Violet")
        with raises(Unsupported):
            await match("group:room")
        async with identity_session(write=True) as sql:
            with raises(Unsupported):
                await fts.ensure_fts_table(object())
            with binding_scope("102", "a", True, preferences=True), raises(Unsupported):
                await fts.delete_episode_ids(sql, [eid])
            with raises(Unsupported):
                await asyncio.create_task(fts.delete_episode_ids(sql, [eid]))
            with raises(Unsupported):
                await fts.delete_episode_ids(sql, [eid, foreign.id])
            with raises(Unsupported):
                await fts.index_episode(sql, SimpleNamespace(id=foreign.id, content=foreign.content, scope_key=SCOPE))
            await sql.commit()
        with raises(Unsupported):
            await fts.delete_episode_ids(sql, [eid])
        for stage in ("open", "rollback", "commit"):
            with raises(Unsupported):
                async with identity_session(write=True) as sql:
                    await fts.index_episode(sql, await sql.get(AIMemEpisode, eid))
                    if stage == "rollback":
                        await sql.rollback()
                    elif stage == "commit":
                        await sql.commit()
                    await sql.execute(text("DELETE FROM aimemepisode_fts_data"))
        with raises(Unsupported):
            async with identity_session() as sql:
                await sql.execute(text("SELECT * FROM aimemepisode_fts"))
        assert await match() == [eid]
        with command_reply(route(), ordered=True):
            assert await match("group:room") == [foreign.id]
            assert (await clear_group_memories("room"))["data"]["deleted_episodes"] == 1
            assert not await match("group:room")
        assert await match() == [eid]
        # A failure after indexing must roll back the SQL episode as well.
        original = fts.index_episode

        async def interrupt(sql, episode):
            await original(sql, episode)
            raise RuntimeError("synthetic interruption")

        with patch.object(fts, "index_episode", interrupt), raises(RuntimeError):
            await AIMemEpisode.create_episode(SCOPE, "101: Magenta", ["101"], WHEN)
        assert not await fts.match_episode_ids([SCOPE], ["Magenta"], 5)
        assert not await AIMemEpisode.search_by_tokens(SCOPE, ["Magenta"])


async def exercise(side, worker):
    sys.addaudithook(offline)
    native = side == "native"
    sys.path.insert(0, str(Path.cwd() if native else worker))
    if native:
        from gsuid_core.utils.database import base_models as db

        assert db._db_type == "sqlite" and Path(db.db_url).resolve().is_relative_to(Path.cwd())
        await db.init_database()
        maker = db.async_maker
    else:
        from plugin_ai.identity import identity_session
        from plugin_bindings import binding_scope
        from plugin_runtime import PluginRuntime
        from sayu_compat import install
        from service_settings import management_scope

        data = Path.cwd() / "data"
        install("fixture", "", data, source_root=Path.cwd())
        runtime = PluginRuntime(data)
        runtime.install(Path.cwd(), "fixture")

        def maker():
            return identity_session(write=True)

    try:
        from gsuid_core.ai_core.memory.database import AIMemEpisode, fts
        from gsuid_core.ai_core.memory.retrieval import lexical

        if native:
            async with db.engine.begin() as conn:
                await conn.run_sync(AIMemEpisode.__table__.create, checkfirst=True)
        else:
            with management_scope(writable=True):
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
        with nullcontext() if native else binding_scope("101", "a", True, preferences=True):
            report = await episodes(maker)
            report.update(await recall())
            report["batch"] = await batch(maker)
        if not native:
            await boundaries(runtime)
    finally:
        if native:
            await db.engine.dispose()
        else:
            await runtime.stop()
    if not native:
        from contracts.storage.orm_retention_contract import raises
        from port_errors import Unsupported

        with raises(Unsupported):
            fts.fts_supported()
        with raises(Unsupported):
            lexical.memory_scope_key(**WHO)
    return report


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
