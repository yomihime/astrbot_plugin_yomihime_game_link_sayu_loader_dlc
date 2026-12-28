"""Compare quote resolution, local audit rows and idempotent reservations without sending messages."""

import argparse
import ast
import asyncio
from contextlib import asynccontextmanager, chdir
from dataclasses import asdict
from datetime import datetime
from importlib.util import find_spec
from pathlib import Path
import sys
import tempfile
import time
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import registry
from sqlmodel import Field, SQLModel

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.ai.ai_journal_contract import PREFIX, reference  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402
from contracts.storage.orm_retention_contract import raises  # noqa: E402

NOW = int(time.time())
CLOCK = SimpleNamespace(time=lambda: NOW)
SESSION = "ws:a:bot:group:room"
CJK = "猫咪日记和图书馆"


def event(*, actor="101", adapter="a", group="room", reply="", reply_id=""):
    from gsuid_core.models import Event

    return Event(bot_id=adapter, user_id=actor, bot_self_id="bot", WS_BOT_ID="ws", real_bot_id=adapter,
                 user_type="group" if group else "direct", group_id=group, msg_id="request",
                 reply_id=reply_id, reply=reply)


@asynccontextmanager
async def oracle(root):
    """Keep the native query and transaction bodies on an independent in-memory database."""
    from gsuid_core.utils.database import base_models as base
    import jieba

    db = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(db, expire_on_commit=False)
    mapping = registry()
    gate = asyncio.Lock()

    class Base(SQLModel, registry=mapping):
        id: int = Field(default=None, primary_key=True)

    def transaction(fn):
        async def wrapped(cls, *args, **kwargs):
            async with maker() as session:
                result = await fn(cls, session, *args, **kwargs)
                await session.commit()
                return result
        return wrapped

    def load(name):
        path = name.replace(".", "/") + ".py"
        module = ModuleType(PREFIX + name)
        module.__package__ = module.__name__.rpartition(".")[0]
        sys.modules[module.__name__] = module
        tree = ast.parse(reference(path))
        if name == "database.models":
            pos = next(i for i, n in enumerate(tree.body) if getattr(n, "name", "") == "AIAutonomyActivity")
            tree.body = [n for n in tree.body[:pos] if isinstance(n, (ast.Import, ast.ImportFrom))] + tree.body[pos:]
        exec(compile(tree, path, "exec"), vars(module))
        module.time = CLOCK
        return module

    tokenizer = jieba.Tokenizer()
    tokenizer.tmp_dir = str(root)
    try:
        with (patch.dict(sys.modules), patch.object(base, "async_maker", maker),
              patch.object(base, "BaseIDModel", Base), patch.object(base, "with_session", transaction),
              patch.object(base, "with_read_session", transaction), patch.object(jieba, "lcut", tokenizer.lcut),
              patch.object(base, "sqlite_gated_write", lambda label: gate, create=True)):
            tables = load("database.outbound")
            activity = load("database.models").AIAutonomyActivity
            async with db.begin() as connection:
                await connection.run_sync(mapping.metadata.create_all)
            lexical = load("memory.retrieval.lexical_query")
            dates = load("memory.retrieval.event_time")
            relevance = load("memory.retrieval.relevance")
            yield SimpleNamespace(tables=tables, out=load("outbound"), activity=activity,
                                  relevance=relevance, lexical=lexical, dates=dates)
    finally:
        await db.dispose()
        mapping.dispose()


def history_cases():
    """All records belong to one disposable HistoryManager partition."""
    from gsuid_core.message_history import get_history_manager

    manager = get_history_manager()
    records = []
    for i, (tag, actor, role, channel, target, age) in enumerate((
        ("plain", "bot", "assistant", "", "101", 4),
        ("old", "bot", "assistant", "", "101", 370),
        ("aside", "bot", "assistant", "", "103", 5),
        ("broadcast", "bot", "assistant", "plugin_broadcast", "103", 5),
        ("command", "bot", "assistant", "command", "", 7),
        ("echo", "bot", "user", "", "101", 12),
        ("self", "101", "user", "", "", 8),
        ("friend", "103", "user", "", "", 15),
    )):
        rec = manager.add_message(
            event(), role, f"quoted {i}", user_name="June", metadata={
                "msg_id": tag, "speech_channel": channel, "reply_to_user_id": target, "reply_to_user_name": "Lee",
            },
        )
        rec.timestamp = NOW - age
        rec.user_id = actor
        records.append(rec)
    return records


async def quotes(api, records):
    out = api.out
    values = {}
    for msg_id in ("plain", "old", "aside", "broadcast", "command", "echo", "self", "friend", "missing", ""):
        ev = event(reply_id=msg_id)
        relation = out.inspect_quote_relation(ev)
        quote = await out.resolve_quote(ev)
        values[msg_id] = (relation, asdict(quote) if quote else None)
    assert values["plain"][0] == (True, False, False, "")
    assert values["old"][0][2] and values["aside"][0][1] and not values["broadcast"][0][1]
    assert values["self"][0][0] is False and values["echo"][0][0] is True
    assert values["friend"][1]["target"] == "June"
    assert not values["missing"][1] and not values[""][1]
    # A supplied reply_to_seq takes precedence over a contradictory message ID.
    linked = out.inspect_quote_relation(event(reply_id="self"), records=records,
                                        primary_link=SimpleNamespace(reply_to_seq=records[2].link.seq))
    assert linked == values["aside"][0]
    return values, linked


async def audit(api, *, chinese):
    table, out = api.tables.OutboundAudit, api.out
    ev = event()
    row = dict(session_id=ev.session_id, group_id="room", text="A report", topic="archive",
               image_handles="res_previous", target_user="102", target_name="Lake", owner_user_id="101")
    assert await table.record(**row, ts=NOW - 9 * 86400) == 1
    assert await table.record(**row, ts=NOW - 20) == 1
    await out.record_outbound(ev=ev, session_id="test", text="Final report", image_id="res_doc,res_alt",
                              topic="Report", target_user="101", target_name="Dawn")
    recent = await table.recent_for_group("room")
    assert [r.text for r in recent] == ["Final report", "A report"]
    assert recent[0].session_id == ev.session_id and recent[0].owner_user_id == ev.user_id
    assert await table.match_by_text(group_id="room", text="A report extra") is None
    assert not await table.match_by_text(group_id="other", text="Final report")
    assert api.tables.match_text_exact_or_prefix(["A report", "A report @a"], "A report @a") == 1
    assert api.tables.session_bot_self_id("ws:a:0:group:room") == ""
    quoted = []
    for text, msg in (("A report @any", ""), ("Final report", "plain"), ("Final report", "command"),
                      ("Final report", "friend"), ("A report extra", "missing"), ("[图片:x]", "")):
        quote = await out.resolve_quote(event(reply=text, reply_id=msg))
        quoted.append(asdict(quote) if quote else None)
    assert quoted[0]["handle"] == "res_previous" and quoted[1]["handle"] == "res_doc"
    assert not quoted[2]["handle"] and quoted[3]["target"] == "June" and quoted[-2:] == [None, None]
    direct = event(group="")
    await out.record_outbound(ev=direct, session_id=direct.session_id, text="Private text", image_id="",
                              topic="", target_user="101")
    direct_quote = await out.resolve_quote(event(group="", reply="Private text"))
    assert direct_quote.target == "101" and direct_quote.topic == "Private text"
    assert not await out.resolve_quote(event(reply="Private text"))
    scores = {}
    for query, bot, since in (("report", "bot", None), ("", "bot", NOW - 5), ("archive", "other", None)):
        rows = await table.search_recent_scored(group_id="room", query=query, bot_self_id=bot, since_ts=since)
        scores[query] = [(r.text, value) for r, value in rows]
    assert len(scores["report"]) == 2 and scores[""] == [("Final report", 0.72)] and not scores["archive"]
    if chinese:
        tokens = api.relevance.extract_query_content_tokens(CJK)
        assert tokens
        assert await table.record(**(row | {"text": CJK, "group_id": "other"}), ts=NOW) == 1
        match, = await table.search_recent_scored(group_id="other", query=CJK)
        scores[CJK] = (tokens, match[1])
    return quoted, scores, [r.model_dump() for r in recent]


async def ledger(api):
    table, out, ev = api.tables.DeliveryLedger, api.out, event()
    first = await out.try_claim_image_delivery(ev, "res_picture", session_id=SESSION)
    duplicate = await out.try_claim_image_delivery(ev, "res_picture", session_id="later")
    assert first.occupied and not duplicate.occupied and duplicate.refuse
    hit = await out.lookup_group_delivery_hit(ev, "res_picture")
    assert hit and hit.session_id == SESSION
    assert await table.find_existing("other", "res_picture") is None
    assert await table.check_and_claim("other", "res_picture", session_id="second") is None
    assert not (await out.try_claim_image_delivery(ev, "not-an-image", session_id=SESSION)).occupied
    await out.release_image_delivery(ev, "res_picture")
    assert not await out.lookup_group_delivery_hit(ev, "res_picture")
    assert await table.purge_expired(before_ts=NOW + 1) == 1
    assert (await out.try_claim_image_delivery(ev, "res_picture", session_id=SESSION)).occupied
    return asdict(first), asdict(duplicate), asdict(hit)


def activity_fields(*, actor="101", name="pilot", stamp=1.5, kind="care_user"):
    return dict(persona_name=name, bot_id="a", bot_self_id="bot", drive_kind=kind,
                target_user_id=actor, target_session_key="group:room", plugins_used_json="[]",
                steps_json="[]", fact_pack_json="{}", summary="A note", open_trails_json="[]",
                delivery_mode="silent_only", step_count=2, duration_ms=88, session_id=SESSION, created_at=stamp)


async def activities(table):
    assert await table.read_feed(persona_name="", limit=0, offset=0) == ([], 0, [], [])
    assert not table.__table__.c.persona_name.nullable
    for options in ({}, {"kind": "group_topic", "stamp": 3.0},
                    {"kind": "group_topic", "stamp": 3.0}, {"name": "other", "stamp": 2.0}):
        assert await table.insert_activity(**activity_fields(**options))
    assert await table.latest_created_at("pilot") == 3.0
    assert await table.user_ids_cared_since("pilot", 0) == ["101"]
    assert await table.group_topic_stats_since("pilot", 1) == {"room": (3.0, 2)}
    assert await table.count_by_persona("pilot") == 3
    feeds = []
    for name in ("", "pilot"):
        rows, count, latest, names = await table.read_feed(persona_name=name, limit=2, offset=1)
        assert [row.id for row in latest] == ([3] if name else [3, 4])
        feeds.append(([r.model_dump() for r in rows], count, [r.model_dump() for r in latest], names))
    latest = await table.list_recent_by_persona("pilot", limit=2)
    assert [row.id for row in latest] == [3, 2]
    archived = await table.list_by_persona("pilot")
    assert await table.delete_by_persona("pilot") == 3
    assert await table.restore_rows(archived) == 3
    return feeds, [r.model_dump() for r in await table.list_by_persona("pilot")]


def lexical_cases(api):
    query, dates = api.lexical, api.dates
    clock = datetime(2025, 1, 13, 12)
    result = {}
    for text in ("", "How many maps did she share yesterday?", "find all reports from the past three days",
                 "上周五的第2份材料", "2024 年 1 月 1 日至 2024-01-07 共有哪些任务", "2023/02/29", "Festivals"):
        tokens = query.query_tokens(text)
        result[text] = (
            tokens, query.sql_like_tokens(tokens), query.query_overlaps_text(text, "many maps"),
            query.query_required_needles(text), query.text_has_query_needles(text, "many maps"),
            query.looks_like_count_query(text), query.attribute_content_tokens(text), query.topic_pin_tokens(text),
            query.looks_like_set_query(text), query.looks_like_sum_query(text),
            query.wants_parallel_document_coverage(text), query.ordinal_index(text),
            query.spread_topic_tokens(text), query.fact_sweep_tokens(text), query.token_search_forms(text),
            dates.event_times_in_text(text, clock), dates.has_relative_time_span(text),
            dates.strip_relative_time_spans(text), dates.query_time_window(text, clock),
            dates.query_explicit_time_range(text), dates.temporal_search_query(text), dates.query_only_item_cap(text),
            dates.effective_event_at({"content": text, "valid_at": "2025-01-13T12:00:00"}, localize=True),
        )
    return result


async def cases(api, records):
    return dict(quotes=await quotes(api, records), audit=await audit(api, chinese=find_spec("jieba") is not None),
                ledger=await ledger(api), activities=await activities(api.activity), lexical=lexical_cases(api))


async def artifact_cases(out):
    from gsuid_core.ai_core.planning.models import AIAgentTask, AIAgentArtifact

    assert not (await out.lookup_res_owner("other")).found
    assert not (await out.lookup_res_owner("res_missing")).found
    task = await AIAgentTask.create_task("Library project", "101", "user_global:101", "a")
    artifact = AIAgentArtifact(id="res_book", root_task_id=task.id, task_id=task.id,
                               artifact_kind="draft", summary="Book details", payload_inline="Sample")
    await AIAgentArtifact.batch_insert_data([artifact])
    info = await out.lookup_res_owner(artifact.id)
    assert info.found and info.owner_user_id == "101" and info.is_draft and not info.task_running
    assert out.speaker_may_take_res(info, "101") and not out.speaker_may_take_res(info, "102")
    assert out.res_owner_refusal(info, "102")
    topic = await out.resolve_artifact_semantic_topic(artifact.id)
    assert "Book details" in topic and "Library project" in topic
    extra = {}
    await out.ensure_outbound_topic_from_artifact(extra, artifact.id)
    assert out.topic_from_extra(extra) == "Book details"


async def boundaries(api, store):
    from gsuid_core.message_history import get_history_manager
    from plugin_bindings import binding_scope
    from port_errors import Unsupported
    from sayu_api.delivery import delivery_scope

    table, audit_table, out = api.tables.DeliveryLedger, api.tables.OutboundAudit, api.out
    row = dict(session_id=SESSION, group_id="room", text="x", topic="", image_handles="", target_user="",
               target_name="", owner_user_id="102")
    ev = event(reply_id="m")
    with raises(Unsupported):
        await out.record_outbound(ev=ev, session_id=SESSION, text="x", image_id="", topic="", target_user="")
    profile = SimpleNamespace(OWNER_WRITES=("account",))
    payload = dict(actor_id="101", adapter_id="a", bot_self_id="bot", message_id="request",
                   conversation_kind="group", group_id="room")
    public = dict(event=payload, private_image=False, public_command=True, ordered_reply=True, capability_id="query")
    with delivery_scope(profile, public), store.delivery(ev):
        get_history_manager().add_message(ev, "assistant", "A message", metadata={"msg_id": "m"})
        assert (await out.resolve_quote(ev)).target == "群内"
        assert not await out.resolve_quote(event(reply="Final report"))
        with raises(Unsupported):
            await out.try_claim_image_delivery(ev, "res_picture", session_id=SESSION)
        with raises(Unsupported):
            out.inspect_quote_relation(event(reply_id="m", actor="102"))
    private = dict(event=payload | dict(conversation_kind="direct", group_id=None), private_image=True,
                   owner_action=True, ordered_reply=True, capability_id="account")
    direct = event(group="", reply="Private text")
    with delivery_scope(profile, private), store.delivery(direct):
        assert (await out.resolve_quote(direct)).topic == "Private text"
        with raises(Unsupported):
            await out.resolve_quote(event(reply="Final report"))
        with raises(Unsupported):
            await out.release_image_delivery(ev, "res_picture")
    with binding_scope("101", "a", True, preferences=True):
        with raises(Unsupported):
            await out.resolve_quote(event(actor="102", reply="Final report"))
        with raises(Unsupported):
            await out.resolve_quote(event(actor="102", reply_id="command"))
        with raises(Unsupported):
            await out.try_claim_image_delivery(event(adapter="b"), "res_picture", session_id=SESSION)
        with raises(Unsupported):
            await audit_table.record(**row)
        with raises(Unsupported):
            await api.activity.insert_activity(**(activity_fields() | {"bot_id": "b"}))
        with raises(Unsupported):
            await asyncio.create_task(out.release_image_delivery(ev, "res_picture"))
        if find_spec("jieba") is None:
            with raises(Unsupported):
                api.relevance.extract_query_content_tokens(CJK)
    with binding_scope("101", "a", True):
        assert await table.find_existing("room", "res_picture")
        with raises(Unsupported):
            await table.release("room", "res_picture")
        with raises(Unsupported):
            await api.activity.delete_by_persona("pilot")
        with raises(Unsupported):
            await out.record_outbound(ev=ev, session_id=SESSION, text="x", image_id="", topic="", target_user="101")
    for actor, adapter in (("102", "a"), ("101", "b")):
        with binding_scope(actor, adapter, True, preferences=True):
            assert not await table.find_existing("room", "res_picture")
            assert not await out.resolve_quote(event(actor=actor, adapter=adapter, reply="Final report"))
            assert not await audit_table.recent_for_group("room")
            assert await api.activity.count_by_persona("pilot") == 0
            assert not (await out.lookup_res_owner("res_book")).found

    async def reserve():
        with binding_scope("101", "a", True, preferences=True):
            return await out.try_claim_image_delivery(event(), "res_race", session_id=SESSION)

    one, two = await asyncio.gather(reserve(), reserve())
    assert sorted((one.occupied, two.occupied)) == [False, True]


async def run(worker, root, loader_only):
    sys.addaudithook(offline)
    sys.path.insert(0, str(worker))
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from sayu_compat import install
    from service_settings import management_scope

    data, previous = root / "data", None
    for reopen in (False, True):
        install("probe", "", data, source_root=root)
        runtime = PluginRuntime(data)
        runtime.install(root, "probe")
        try:
            from gsuid_core.ai_core import database, outbound
            from gsuid_core.ai_core.database import outbound as tables
            from gsuid_core.ai_core.memory.retrieval import relevance, lexical_query, event_time

            assert {"aiautonomyactivity", "deliveryledger", "outboundaudit"}.isdisjoint(SQLModel.metadata.tables)
            assert database.DeliveryLedger is tables.DeliveryLedger and database.OutboundAudit is tables.OutboundAudit
            api = SimpleNamespace(tables=tables, out=outbound, activity=database.AIAutonomyActivity,
                                  relevance=relevance, lexical=lexical_query, dates=event_time)
            with management_scope(writable=True):
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
            with binding_scope("101", "a", True, preferences=True):
                if reopen:
                    assert previous.relevance._segmenter.tokenizer is None
                    with raises(Unsupported):
                        previous.lexical.query_tokens("a retired search")
                    with raises(Unsupported):
                        await previous.out.resolve_quote(event(reply="Final report"))
                    with raises(Unsupported):
                        await previous.tables.DeliveryLedger.check_and_claim("room", "res_reopen")
                    assert await tables.DeliveryLedger.find_existing("room", "res_picture")
                    assert (await outbound.resolve_quote(event(reply="Final report"))).handle == "res_doc"
                    assert await api.activity.count_by_persona("pilot") == 3
                    continue
                original, records = None, history_cases()
                if not loader_only:
                    async with oracle(root) as native:
                        original = await cases(native, records)
                with patch.object(api.out, "time", CLOCK), patch.object(api.tables, "time", CLOCK):
                    result = await cases(api, records)
                assert bool(api.relevance._segmenter.tokenizer) == (find_spec("jieba") is not None)
                if original:
                    for name, expected in original.items():
                        assert result[name] == expected, name
                await artifact_cases(outbound)
            await boundaries(api, runtime.orm.history)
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
    print("Passed owner-scoped quote resolution, audit, delivery deduplication and activity checks",
          "(worker only)" if args.loader_only else "(including native comparison)")
