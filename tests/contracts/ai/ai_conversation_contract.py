"""Compare in-memory chat, evidence, nested turns and scheduler state."""

import asyncio
import os
import sys
import time
from contextlib import nullcontext
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace

from contracts.support.native_contract import offline


def autonomy_probes(script):
    return (("ai_core.autonomy.tools", script, (
        "build_command_event run_guarded_command execute_command_hit run_bot_command safe_filename "
        "write_artifact parse_note_scope_header artifact_put send_message_by_ai build_autonomy_tools"
    )),)


async def check_autonomy(loader: bool, sdk: bool):
    from gsuid_core.ai_core.autonomy import tools

    if loader:
        from plugin_bindings import binding_scope
        from port_errors import Unsupported

    observations = []

    async def observe(hit, ev):
        assert ev.user_pm == 6 and ev.command == hit.keyword
        observations.append([ev.user_id, ev.bot_id, ev.group_id, ev.text, ev.user_type, ev.WS_BOT_ID])
        return "observed"

    hits = [
        tools.CommandHit("Garden", "Guide", "prefix", "mint", 6, 6),
        tools.CommandHit("Garden", "Guide", "prefix", "mint admin", 1, 6),
        tools.CommandHit("Garden", "Guide", "prefix", "mint private", 6, 2),
    ]
    args = dict(whitelist=frozenset({"reader"}), persona_name="probe", bot_id="test",
                bot_self_id="fixture", ws_bot_id="offline", hits=hits, executor=observe)

    async def command(text, target="", group=None):
        return await tools.run_guarded_command(text, target_user_id=target, group_id=group, **args)

    data = {}
    with binding_scope("reader", "test", True) if loader else nullcontext():
        data["commands"] = [
            await command(" mint ", group="garden"), await command("mint tea", " reader "),
            await command("mint admin"), await command("mint private"), await command("mint", "foreign"),
            await command(""), await command("missing"),
        ]
        assert len(observations) == 2
        data["events"] = observations
        data["missing"] = await tools.execute_command_hit(hits[0], tools.build_command_event(
            command_text="mint", keyword="mint", user_id="reader", group_id=None, bot_id="test",
            bot_self_id="fixture", ws_bot_id="offline"))
        if loader:
            args["whitelist"] = frozenset({"foreign"})
            try:
                await command("mint", "foreign")
            except Unsupported:
                assert len(observations) == 2
            else:
                raise AssertionError("caller whitelist granted a foreign identity")

    data["notes"] = [
        tools.safe_filename("../笔记-1?"), tools.safe_filename("..."),
        tools.parse_note_scope_header("<!-- gscore-scope: group:g | owner: reader -->\nbody"),
        tools.parse_note_scope_header("body\n<!-- gscore-scope: group:g -->"),
        tools.write_artifact("example", "字" * 12000, persona_name="probe"),
        await tools.artifact_put(None, summary="empty", payload=" "),
    ]
    assert tools.get_active_guard() is None
    data["outside"] = [await tools.run_bot_command(None, "mint"), await tools.send_message_by_ai(None, "hello")]
    state = tools.GuardState("probe", frozenset({"reader"}), {}, "test", "fixture", "offline")
    token = tools.bind_guard(state)
    try:
        state.allowed_users["reader"] = SimpleNamespace(private_scope_allowed=False, allow_private_push=False)
        data["denials"] = [
            await tools.run_bot_command(None, "mint", "foreign"),
            await tools.send_message_by_ai(None, " "),
            await tools.send_message_by_ai(None, "test", group_id="other"),
            await tools.send_message_by_ai(None, "test", user_id="foreign"),
            await tools.send_message_by_ai(None, "test"),
        ]
        state.allowed_users["reader"].private_scope_allowed = True
        data["denials"].append(await tools.send_message_by_ai(None, "test", user_id="reader"))
        if loader:
            state.allowed_users["reader"].allow_private_push = True
            for operation in (lambda: tools.artifact_put(None, "note", "text"),
                              lambda: tools.send_message_by_ai(None, "test", user_id="reader")):
                try:
                    await operation()
                except Unsupported:
                    continue
                raise AssertionError("unauthorized autonomy operation")
    finally:
        tools.reset_guard(token)
    assert tools.get_active_guard() is None
    if sdk:
        from pydantic_ai.tools import Tool

        mounted = tools.build_autonomy_tools()
        assert all(isinstance(t, Tool) and tools.autonomy_tool_allowed(t.name) for t in mounted)
        assert mounted[3].function is tools.send_message_by_ai
        data["tools"] = [item.name for item in mounted[:4]]
    elif loader:
        try:
            tools.build_autonomy_tools()
        except Unsupported:
            pass
        else:
            raise AssertionError("tool assembly without SDK")
    return data


def background_probes(script):
    return (
        ("ai_core.async_delivery", script, (
            "has_live_async_channel resolve_live_bot resolve_live_session build_delivery_event "
            "build_delivery_event_from sanitize_fallback_spoken build_delivery_hints"
        )),
        ("ai_core.background_tools", script, (
            "should_detach_background run_with_background_grace cancel_background_tools_for_names "
            "shutdown_background_tools"
        )),
        ("ai_core.meme.selector", script, "commit_pick"),
    )


async def check_background(ev, session, *, loader):
    from gsuid_core.ai_core import async_delivery as delivery
    from gsuid_core.ai_core import background_tools as tasks
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.bot import Bot

    sid = ev.session_id
    clean = delivery.build_delivery_event_from(ev)
    assert clean.session_id == sid and clean.msg_id == "" and not clean.raw_text
    assert await delivery.resolve_live_session(sid, clean, None) is session
    assert not delivery.has_live_async_channel(ev, None)
    assert delivery.resolve_live_bot("", ev, None) is None
    adapter = SimpleNamespace(bot=object())
    bot = Bot(adapter, ev)
    context = ToolContext(bot=bot, ev=ev, parent_session_id=sid)
    ctx = SimpleNamespace(deps=context)
    assert delivery.resolve_live_bot("", clean, bot).bot is adapter
    assert tasks.should_detach_background(context)
    for extra in ({"return_mode": "return"}, {"source": "mcp_server"}, {"parent_create_by": "TEST"}):
        assert not tasks.should_detach_background(ToolContext(bot=bot, ev=ev, extra=extra))
    if loader:
        from sayu_api.connection import CommandChannel

        reply = Bot(SimpleNamespace(bot=CommandChannel(None)), ev)
        assert not delivery.has_live_async_channel(ev, reply)
        assert delivery.resolve_live_bot("", ev, reply) is None

    calls, wakes = [], []
    release = asyncio.Event()
    received = asyncio.Event()

    async def run(*, user_message, bot, ev, return_mode, is_framework_injection):
        assert bot.bot is adapter and ev.session_id == sid and not ev.msg_id
        wakes.append(("nested-result" in user_message, return_mode, is_framework_injection))
        received.set()
        return ""

    session.persona_name = None
    session.last_run_sent_visible_reply = session.last_run_sent_image = False
    session.run = run

    async def compute():
        calls.append("start")
        if loader:
            from plugin_bindings import _current
            from target_transport import current_reply

            assert current_reply() is None and _current.get() is None
        await release.wait()
        return "nested-result"

    async def dispatch(name, *, grace=0):
        return await tasks.run_with_background_grace(
            name=name, label="read", ctx=ctx, call=compute, timeout=10, grace_seconds=grace,
            track_health=False, raw_passthrough=True, args_key="same",
        )

    try:
        finished, ack = await dispatch("read")
        assert not finished and ack
        again, repeated = await dispatch("read")
        assert not again and repeated != ack and calls == ["start"]
        release.set()
        await asyncio.wait_for(received.wait(), timeout=5)
        assert wakes == [(True, "by_bot", True)]
        immediate = await dispatch("ready", grace=5)
        assert immediate == (True, "nested-result")
        release.clear()
        assert not (await dispatch("revoked"))[0]
        assert tasks.cancel_background_tools_for_names(["different"]) == 0
        assert tasks.cancel_background_tools_for_names(["revoked"]) == 1
        assert not (await dispatch("end"))[0]
        assert await tasks.shutdown_background_tools() == 1
        assert len(wakes) == 1
        return [calls, wakes, immediate, delivery.sanitize_fallback_spoken("result\nartifact: hidden")]
    finally:
        release.set()
        await tasks.shutdown_background_tools()


def probes():
    script = "tests/contracts/ai/ai_conversation_contract.py"
    return (
        *autonomy_probes(script),
        *background_probes(script),
        ("ai_core.persona.mood", script, (
            "MoodState MoodType update_mood get_mood_state count_mood_states clear_mood_states"
        )),
    )


def event():
    from gsuid_core.models import Event

    return Event(
        user_id="reader", bot_id="test", bot_self_id="fixture", user_type="direct",
        msg_id="first", raw_text="mint", text="mint", user_pm=6,
    )


def register_commands():
    from gsuid_core.sv import SV

    ordinary = SV("Garden", pm=6)
    moderator = SV("Hearth", pm=1)

    @ordinary.on_fullmatch("mint")
    @moderator.on_prefix("mint tea")
    async def route(bot, ev):
        raise AssertionError("discovery must not invoke commands")


async def schedule(inbox, turn):
    now = time.time()
    delivered = []
    queue = asyncio.PriorityQueue()
    ws = SimpleNamespace(queue=queue)

    async def sleep(duration):
        nonlocal now
        now += duration
        await asyncio.sleep(0)

    async def collect(batch, connection):
        assert connection is ws
        delivered.append([batch.session_id, batch.head_seq, batch.backfill, batch.active_seq])
        return inbox.TurnOutcome(True, False, frozenset((batch.active_seq,)))

    scheduler = inbox.InboxScheduler(clock=lambda: now, sleep=sleep, runner=collect)
    entry = turn.primary
    scheduler.submit(ws, entry)
    assert scheduler.has_active_session(turn.session_id)
    ctx = await asyncio.wait_for(queue.get(), 2)
    try:
        await ctx.coro
    finally:
        queue.task_done()
    assert not scheduler.has_active_session(turn.session_id)
    assert entry.item.state == "answered" and len(delivered) == 1
    scheduler.reset_session(turn.session_id)
    return [ctx.name, ctx.priority, delivered, entry.item.state]


async def observe(runtime):
    from gsuid_core.ai_core import followup_window as window
    from gsuid_core.ai_core import inbox
    from gsuid_core.ai_core.autonomy.tools import scan_plugin_commands, select_command
    from gsuid_core.ai_core.buildin_tools import list_plugin_commands, read_chat_history
    from gsuid_core.ai_core.evidence.store import (
        Observation,
        get_evidence_store,
        notify_credential_changed,
    )
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.ai_core.session_registry import get_ai_session_registry
    from gsuid_core.message_history import get_history_manager

    def caller(actor):
        if runtime is None:
            return nullcontext()
        from plugin_bindings import binding_scope

        return binding_scope(actor, "test", True, preferences=True)

    ev = event()
    sid, uid = ev.session_id, ev.user_id
    decisions = await check_autonomy(runtime is not None, find_spec("pydantic_ai") is not None)
    result = {"inbox": inbox.__all__, "assembly": decisions.pop("tools", "sdk unavailable"),
              "autonomy": decisions}
    from gsuid_core.ai_core.meme import selector
    from gsuid_core.ai_core.persona import mood

    with caller(uid):
        selector.commit_pick(sid, "sample")
        assert selector._is_on_cooldown(sid, 60)
        assert selector._get_recent_sent(sid, 3) == ["sample"]
        initial = await mood.update_mood("fixture", "group", "praise", trigger="thanks")
        assert initial.mood == mood.MoodType.HAPPY and mood.count_mood_states("fixture") == 1
        result["mood"] = [initial.mood.value, initial.trigger]
    if runtime:
        with caller("another"):
            assert await mood.get_mood_state("fixture", "group") is None
            assert not selector._get_recent_sent(sid, 3)
    with caller(uid):
        assert await mood.get_mood_state("fixture", "group") is initial
        assert mood.clear_mood_states("fixture") == 1
        matches = scan_plugin_commands()
        assert any(item.keyword == "mint" for item in matches)
        choice = select_command("mint tea please", matches)
        assert choice.denied and choice.hit.keyword == "mint tea"
        result["choice"] = [choice.hit.sv_name, choice.hit.trigger_type, choice.reason]
        ctx = SimpleNamespace(deps=ToolContext(ev=ev))
        listing = await list_plugin_commands(ctx, "mint")
        assert "mint tea" in listing
        result["commands"] = listing
        result["absent"] = await list_plugin_commands(ctx, "absent")

        params = (sid, uid, 40, 200)
        window.note_hard_trigger(*params)
        assert window.in_followup_window(*params)
        window.record_gate_outcome("rule_pass")
        result["window"] = [window.get_followup_window_state(*params)]
        result["window"].append(window.record_soft_reply(sid, uid, max_replies=1))
        result["window"].append(window.get_followup_window_state(*params, max_replies=1))
        assert len(window.list_active_windows(40, 200)) == 1
        stores = get_evidence_store(sid)
        obs = Observation("ob_one", sid, "list", "garden", uid, 1, uid, "auth_required", time.time(), "mint", "")
        stores.append(obs)
        assert stores.find("ob_one") is obs
        notify_credential_changed("garden", "test", uid, sid)
        result["observations"] = [x.summary for x in stores.recent(limit=4, within_s=60, now=time.time())]
        history = get_history_manager()
        record = history.add_message(ev, role="user", content="mint tea", user_name="reader",
                                     metadata={"msg_id": "first"})
        assert record is not None
        record.timestamp = float(os.environ["SAYU_FIXTURE_TIMESTAMP"])
        result["history"] = await read_chat_history(ctx, query="mint")
        assert "mint tea" in result["history"]
        result["missing"] = await read_chat_history(ctx, query="unrelated-term")
        result["list"] = await read_chat_history(ctx, session_id="list")
        result["foreign"] = await read_chat_history(ctx, session_id="private:someone")
        assert "mint tea" not in result["foreign"]
        registry = get_ai_session_registry()
        session = SimpleNamespace(_session_logger=None, thread_backfill_due=False, history=[], max_history=3,
                                  persona_name="Parent")
        assert inbox.backfill_due_for(sid)
        registry.set_ai_session(sid, session)
        from gsuid_core.ai_core.capability_agents.runner import delegator_persona_name

        assert delegator_persona_name(ev) == "Parent"
        assert delegator_persona_name(ev, "Explicit") == "Explicit"
        if runtime is not None:
            with caller("other"):
                assert delegator_persona_name(ev) != "Parent"
        if find_spec("pydantic_ai") is not None:
            result["background"] = await check_background(ev, session, loader=runtime is not None)
        else:
            result["background"] = "sdk unavailable"
        assert not inbox.backfill_due_for(sid)
        assert registry.cleanup_long_ai_history() == 0
        await registry.start_cleanup_loop()
        await asyncio.sleep(0)
        assert not registry._cleanup_task.done()
        await registry.stop_cleanup_loop()
        turn = inbox.single_turn_from_event(ev, "Garden")
        marker = inbox.bind_turn(turn)
        try:
            assert inbox.current_turn() is turn and turn.primary.event is ev
            from gsuid_core.ai_core.inbox.turn import detached_turn_scope

            with detached_turn_scope():
                assert inbox.current_turn() is None
            assert inbox.current_turn() is turn
            result["block"] = inbox.render_pending_block(turn, [record], ["one", "two"])
            from gsuid_core.ai_core.inbox.blocks import quote_fact_lines

            result["quotes"] = await quote_fact_lines(turn, [record])
        finally:
            inbox.reset_turn(marker)
        result["queued"] = await schedule(inbox, turn)
        assert not result["queued"][2][0][2]
        assert inbox.get_inbox_scheduler() is inbox.get_inbox_scheduler()
        result["wake"] = [
            inbox.classify_wake(user_type=kind, at_self=at, reply_to_author=None, raw_text=text,
                                wake_names=["Garden"], in_followup=follow, has_at_others=False)
            for kind, at, text, follow in (("direct", False, "hi", False), ("group", True, "", False),
                                           ("group", False, "Garden?", False), ("group", False, "more", True))
        ]
    if runtime is not None:
        from port_errors import Unsupported

        with caller("other"):
            assert not window.in_followup_window(*params)
            assert not get_ai_session_registry().has_ai_session(sid)
            assert get_evidence_store(sid).find("ob_one") is None
            for action in (registry.get_all_ai_sessions, lambda: stores.find("ob_one"),
                           lambda: stores.observations, lambda: stores.append(obs)):
                try:
                    action()
                except Unsupported:
                    continue
                raise AssertionError("conversation state escaped its owner")
    with caller(uid):
        assert registry.get_ai_session(sid) is session
        assert await registry.aremove_ai_session(sid)
        assert not registry.has_ai_session(sid) and inbox.backfill_due_for(sid)
        result["silence"] = [window.record_gate_silence(sid, uid) for _ in range(3)]
        result["stats"] = window.get_gate_stats()
    return result


OPTIONAL_DEPENDENCIES = {
    key: ("pydantic_ai", "sdk unavailable") for key in ("assembly", "background")
}


async def exercise(side, worker):
    sys.addaudithook(offline)
    work = Path.cwd()
    if side == "native":
        sys.path.insert(0, str(work))
        from gsuid_core.utils.database import base_models

        await base_models.init_database()
        try:
            register_commands()
            return await observe(None)
        finally:
            await base_models.engine.dispose()

    sys.path.insert(0, str(worker))
    from plugin_runtime import PluginRuntime
    from sayu_compat import install
    from service_settings import management_scope

    data = work / "data"
    name = Path(__file__).stem
    install(name, "", data, runtime_mode="package")
    runtime = PluginRuntime(data)
    runtime.install(work, name)
    try:
        with management_scope(writable=True):
            register_commands()
            result = await observe(runtime)
            from gsuid_core.ai_core.inbox import get_inbox_scheduler
            from gsuid_core.ai_core.session_registry import get_ai_session_registry
            from plugin_bindings import binding_scope
            from port_errors import Unsupported

            with binding_scope("reader", "test", True, preferences=True):
                registry = get_ai_session_registry()
                await registry.start_cleanup_loop()
                cleanup = registry._cleanup_task
                await asyncio.sleep(0)
    finally:
        await runtime.stop()
    assert cleanup.cancelled() or (cleanup.done() and cleanup.exception() is None)
    try:
        get_inbox_scheduler()
    except Unsupported:
        return result
    raise AssertionError("inactive generation exposed its scheduler")
