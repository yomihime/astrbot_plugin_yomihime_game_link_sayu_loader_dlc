"""Compare in-memory chat, evidence, nested turns and scheduler state."""

import asyncio
from contextlib import nullcontext
from importlib.util import find_spec
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts.ai.ai_autonomy_cases import check_autonomy, probes as autonomy_probes  # noqa: E402
from contracts.ai.ai_background_cases import check_background, probes as background_probes  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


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
    from gsuid_core.ai_core import followup_window as window, inbox
    from gsuid_core.ai_core.autonomy.tools import scan_plugin_commands, select_command
    from gsuid_core.ai_core.buildin_tools import list_plugin_commands, read_chat_history
    from gsuid_core.ai_core.evidence.store import Observation, get_evidence_store, notify_credential_changed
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
    from gsuid_core.ai_core.persona import mood
    from gsuid_core.ai_core.meme import selector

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


if __name__ == "__main__":
    compare(__file__, exercise, __doc__, optional={
        key: ("pydantic_ai", "sdk unavailable") for key in ("assembly", "background")
    })
