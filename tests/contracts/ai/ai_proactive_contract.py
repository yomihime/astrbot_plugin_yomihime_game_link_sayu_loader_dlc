"""Compare session logs, DM leases, gate decisions and current-command emission."""

import asyncio
from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


def probes(script="tests/contracts/ai/ai_proactive_contract.py"):
    return (
        ("ai_core.autonomy.delivery", script, (
            "output_is_failed output_is_skipped extract_facts parse_footer fact_summary take_is_grounded "
            "route_delivery stage_text peek_autonomy_merge ack_autonomy_merge"
        )),
        ("ai_core.proactive.dispatcher", script, "get_dispatcher make_target_key"),
        ("ai_core.proactive.dispatcher.UnifiedProactiveDispatcher", script, (
            "register_send get_recent_heartbeat_count should_suppress_heartbeat should_suppress_by_rate "
            "would_repeat_heartbeat stage_merge_context peek_staged consume_staged"
        )),
        ("ai_core.proactive.dm_lease", script, (
            "grant_dm_lease get_active_dm_lease renew_dm_lease revoke_dm_lease"
        )),
        ("ai_core.proactive.emitter", script, "emit_proactive_message resolve_event_session_identity"),
        ("ai_core.proactive.policy", script, (
            "ProactiveGateInput ProactiveGateDecision evaluate_proactive_gate dm_allowed "
            "check_target_rate_and_gap is_session_busy is_session_scope_banned is_dm_reciprocity_blocked"
        )),
        ("ai_core.proactive.speak", script, (
            "ComposeOutcome build_proactive_speak_system_prompt compose_autonomy_message run_proactive_speak_agent"
        )),
        ("ai_core.database.models.UserFavorability", script, "record_proactive_dm_sent get_dm_unanswered_streaks"),
        ("ai_core.session_logger", script, "AISessionLogger"),
        ("ai_core.session_logger.AISessionLogger", script, "log_run_start log_run_end log_proactive_emission close"),
        ("ai_core.context_assembly", script, (
            "build_session_system_prompt_with_meta assemble_dynamic_context suffix_allowed_blocks master_title_turn_hint"
        )),
        ("ai_core.ai_router", script, "get_ai_session"),
        ("ai_core.heartbeat.decision", script, "run_heartbeat hook_cites_human_span"),
        ("ai_core.heartbeat.inspector", script, (
            "start_heartbeat_inspector stop_heartbeat_inspector is_heartbeat_running has_meaningful_human_activity"
        )),
    )


def event():
    from gsuid_core.models import Event

    return Event(user_id="101", bot_id="test", bot_self_id="456", user_type="direct", msg_id="fixture")


@contextmanager
def command(ev, runtime):
    from contracts.ai.ai_media_cases import ReplySink

    sink = ReplySink()
    if runtime is None:
        sink.bot_id, sink.bot_self_id, sink.ev = ev.bot_id, ev.bot_self_id, ev
        yield sink, sink.frames
        return

    from gsuid_core.bot import Bot
    from target_transport import command_reply

    envelope = dict(conversation_kind="direct", actor_id=ev.user_id, adapter_id=ev.bot_id,
                    bot_self_id=ev.bot_self_id, message_id=ev.msg_id)
    with command_reply(envelope, ordered=True) as route:
        bot = Bot(None, ev)
        bot._reply_route = route
        bot._dispatched = True
        bot._record_reply = sink.record
        yield bot, sink.frames
        assert route.frames == [[{"text": "The garden is ready"}]]


def exercise_dm(p, ev):
    uid, adapter = ev.user_id, ev.bot_id
    assert p.get_active_dm_lease(uid, adapter) is None
    lease = p.grant_dm_lease(uid, "智能助手", adapter, "first", ttl_seconds=180)
    assert p.get_active_dm_lease(uid).issued_at == lease.issued_at
    renewed = p.renew_dm_lease(uid, adapter, ttl_seconds=360)
    active = p.get_active_dm_lease(uid, adapter)
    read = [renewed, active.persona_name, active.source_group_id, active.expires_at > lease.expires_at]
    read.extend([p.revoke_dm_lease(uid, adapter), p.revoke_dm_lease(uid, adapter)])
    p.grant_dm_lease(uid, "Garden", adapter, ttl_seconds=-1)
    assert p.get_active_dm_lease(uid, adapter) is None
    return read


def exercise_policy(p, dispatcher, ev):
    key = "other"
    inp = dict(target_key=key, persona_name="Garden", channel="heartbeat", is_direct=True)
    verdicts = [asdict(p.evaluate_proactive_gate(p.ProactiveGateInput(**inp, **flags))) for flags in (
        {}, {"scope_banned": True}, {"ai_enabled": False}, {"session_busy": True},
        {"check_c8_gap": True, "c8_gap_blocked": True}, {"dm_reciprocity_blocked": True},
        {"check_rate": True, "rate_blocked": True}, {"last_human_age_sec": 1, "human_busy_sec": 60},
    )]
    verdicts.extend(p.dm_allowed(target_is_master=a, has_prior_dm=b, explicit_request=c)
                    for a, b, c in ((False, False, False), (False, False, True), (True, False, False)))
    dispatcher.register_send(key, "heartbeat", "The garden is ready", persona_name="Garden")
    verdicts.extend([
        p.is_session_busy(ev.session_id), p.is_session_scope_banned(ev.session_id),
        p.check_target_rate_and_gap(dispatcher, key, persona_name="Garden", max_per_hour=1),
        dispatcher.would_repeat_heartbeat(key, "The garden is ready", persona_name="Garden"),
        dispatcher.get_recent_heartbeat_count(key, persona_name="Garden"),
    ])
    dispatcher.stage_merge_context(key, "rain", now=300)
    assert dispatcher.peek_staged(key, now=301)
    verdicts.append(bool(dispatcher.consume_staged(key, now=301)))
    assert not dispatcher.peek_staged(key, now=302)
    return verdicts


def exercise_autonomy(ev, dispatcher):
    from gsuid_core.ai_core.autonomy import delivery as d
    from gsuid_core.ai_core.autonomy.models import AutonomyStepTrace, DeliveryPin, DeliveryPlan
    from gsuid_core.ai_core.proactive.dispatcher import make_target_key

    steps = [
        AutonomyStepTrace(1, "list_plugin_commands", "", "available"),
        AutonomyStepTrace(2, "water", "", "unconfirmed", is_error=True),
        AutonomyStepTrace(3, "inspect", "", "sprouting res_leaf"),
        AutonomyStepTrace(4, "send", "", "已跳过发送"),
    ]
    facts = d.extract_facts(steps)
    assert facts.factual_observations == ["sprouting res_leaf"] and facts.generated_resources == ["res_leaf"]
    parsed = d.parse_footer(f"DRIVE: care_user\nTARGET: {ev.user_id}\nOUTCOME: found\nFACT: sprouting")
    assert d.take_is_grounded(parsed, steps) and not d.take_is_grounded(parsed, steps[:2])
    key = make_target_key(ev.group_id, ev.user_id)
    pin = DeliveryPin(ev.user_id, None, False, "close", ev.bot_id, ev.bot_self_id, "", key, 100)
    plan = DeliveryPlan(parsed.drive, parsed.target, parsed.summary, True, True, False, 600,
                        [pin], [], frozenset(), frozenset(), frozenset())
    decision = d.route_delivery(plan)
    assert decision.mode == "staged_merge" and decision.pin == pin
    dispatcher.stage_merge_context(key, d.stage_text("", facts), source="autonomy", persona_name="Garden")
    note = d.peek_autonomy_merge(ev, "Garden")
    assert "sprouting" in note and d.peek_autonomy_merge(ev, "Garden") == note
    d.ack_autonomy_merge(ev, "Garden")
    assert not d.peek_autonomy_merge(ev, "Garden")
    plan.served_user_ids = frozenset({ev.user_id})
    return [asdict(parsed), asdict(facts), note, asdict(decision), asdict(d.route_delivery(plan))]


async def exercise_speak(p, ev):
    persona = "智能助手"
    prompt = p.build_proactive_speak_system_prompt(persona, "A local garden", include_meme_protocol=False)
    outcome = await p.run_proactive_speak_agent(persona_name=persona, event=ev, system_prompt=prompt,
                                               user_prompt="hello", create_by="fixture", session_id=ev.session_id)
    invalid = await p.compose_autonomy_message(persona_name=persona, event=ev, draft="", recent_context="",
                                              target_is_master=False)
    return [sha256(prompt.encode()).hexdigest(), asdict(outcome), asdict(invalid)]


def exercise_logs(ev):
    from gsuid_core.ai_core.session_logger import AISessionLogger

    logger = AISessionLogger(ev.session_id, create_by="Garden")
    logger.log_run_start()
    logger.log_run_end()
    logger.log_proactive_emission(source="tool", content="fixture", trigger_reason="local")
    logger.close()
    doc = json.loads(logger._file_path.read_bytes())
    assert doc["session_id"] == ev.session_id
    return logger, [doc["create_by"], [v["type"] for v in doc["entries"]]]


async def exercise_router(ev):
    from gsuid_core.ai_core.ai_router import get_ai_session
    from gsuid_core.ai_core.context_assembly import build_session_system_prompt_with_meta
    from gsuid_core.ai_core.gate import AIDisabledError

    text, stamp = await build_session_system_prompt_with_meta(ev, "智能助手", clock_date="2026-01-01")
    assert text and stamp > 0
    try:
        await get_ai_session(ev)
    except (AIDisabledError, ValueError) as error:
        return [type(error).__name__, str(error), sha256(text.encode()).hexdigest()]
    raise AssertionError("unexpected model-backed session")


async def exercise_heartbeat(ev):
    from gsuid_core.ai_core import heartbeat as hb
    from gsuid_core.ai_core.gate import AIDisabledError
    from gsuid_core.ai_core.heartbeat.decision import hook_cites_human_span
    from gsuid_core.ai_core.heartbeat.inspector import has_meaningful_human_activity
    from gsuid_core.message_history import MessageRecord

    records = [MessageRecord("user", "Can we grow some mint here?", ev.user_id)]
    assert not hb.start_heartbeat_inspector() and not hb.is_heartbeat_running()
    assert hb.stop_heartbeat_inspector()
    result = [has_meaningful_human_activity(records, group_id=""),
              hook_cites_human_span("grow some mint", [r.content for r in records]),
              await hb.run_heartbeat(ev, [], "智能助手")]
    try:
        await hb.run_heartbeat(ev, records, "智能助手")
    except AIDisabledError as error:
        return [*result, type(error).__name__, error.capability]
    raise AssertionError("heartbeat did not enforce the disabled model gate")


async def exercise_dynamic(ev, runtime):
    from gsuid_core.ai_core.context_assembly import assemble_dynamic_context
    from gsuid_core.ai_core.entity_index import register_entity_surface
    from gsuid_core.ai_core.hooks import AgentHookContext, AgentHookPoint
    from gsuid_core.ai_core.interaction_scaffold import TurnGraph

    args = dict(query="今天呢", user_id=ev.user_id, bot_id=ev.bot_id, persona_name="Garden",
                mood_key=ev.user_id, memory_context_text="keep mint in the shade")
    register_entity_surface("迷迭香", "香草", "Garden")
    history = f"种花(用户ID:{ev.user_id}): 迷迭香怎么样"
    direct, actionable = await assemble_dynamic_context(**args, event=ev, history_context=history)
    assert 0 <= direct.index(history) < direct.index("keep mint") and "迷迭香→香草→Garden" in direct
    other, _ = await assemble_dynamic_context(**args, history_context="路人(用户ID:other): 迷迭香怎么样")
    assert "迷迭香→香草→Garden" not in other
    turns = []
    for addressed in (False, True):
        graph = TurnGraph("group", args["query"], "Garden", addressed, ev.user_id, call_to_self=addressed)
        ctx = AgentHookContext(point=AgentHookPoint.COMPOSE_CONTEXT, turn_graph=graph)
        ctx.blocks.update(voice_anchor="conversational", task="A" * 249, relationship="B" * 100,
                          presence="attending", inbox_pending="next request")
        text, active = await assemble_dynamic_context(**args, hook_ctx=ctx, history_context="earlier")
        assert all(word in text for word in ("conversational", "next request", "earlier"))
        assert ("keep mint" in text) == addressed and ("A" * 249 in text) == addressed
        assert "attending" not in text
        if addressed:
            assert ctx.blocks["relationship"] == "B" * 50 + "…"
        turns.append((text, active))
    if runtime:
        from port_errors import Unsupported

        foreign = event()
        foreign.user_id = "other"
        ctx = AgentHookContext(point=AgentHookPoint.COMPOSE_CONTEXT, ev=foreign)
        for override in (dict(user_id="other"), dict(bot_id=""), dict(group_id="outside"),
                         dict(event=foreign), dict(hook_ctx=ctx)):
            try:
                await assemble_dynamic_context(**(args | override))
            except Unsupported:
                continue
            raise AssertionError("dynamic context escaped its authorization")
    return [direct, actionable, other, turns]


async def observe(runtime):
    from gsuid_core.ai_core import proactive as p
    from gsuid_core.ai_core.proactive.dispatcher import get_dispatcher
    from gsuid_core.ai_core.database.models import UserFavorability
    from gsuid_core.ai_core.session_logger import AISessionLogger

    def caller(actor):
        if runtime is None:
            return nullcontext()
        from plugin_bindings import binding_scope

        return binding_scope(actor, "test", True, preferences=True)

    ev = event()
    uid = ev.user_id
    report = {"exports": sorted(p.__all__)}
    with caller(uid):
        dispatcher = get_dispatcher()
        report["policy"] = exercise_policy(p, dispatcher, ev)
        report["leases"] = exercise_dm(p, ev)
        report["autonomy"] = exercise_autonomy(ev, dispatcher)
        report["speak"] = await exercise_speak(p, ev)
        report["heartbeat"] = await exercise_heartbeat(ev)
        log, report["logger"] = exercise_logs(ev)
        report["chat"] = await exercise_router(ev)
        report["dynamic"] = await exercise_dynamic(ev, runtime)
        await UserFavorability.create_user_favorability(uid, "test", "智能助手")
        assert not await p.is_dm_reciprocity_blocked(uid, "智能助手")
        with command(ev, runtime) as (bot, frames):
            async def send(text):
                return await p.emit_proactive_message(
                    ev, text, source="autonomy", trigger_reason="garden", persona_name="智能助手", bot=bot,
                )

            report["delivery"] = [await send(""), await send("The garden is ready"), await send("again")]
            assert report["delivery"] == [False, True, False] and len(frames) == 1
            report["frames"] = frames
        assert p.get_active_dm_lease(uid, "test") is not None
        assert await UserFavorability.record_proactive_dm_sent(uid, "test", "智能助手", 123)
        report["reciprocity"] = await p.is_dm_reciprocity_blocked(uid, "智能助手")
        assert report["reciprocity"]
    if runtime:
        from port_errors import Unsupported

        from gsuid_core.ai_core.autonomy.delivery import ack_autonomy_merge, peek_autonomy_merge

        with caller("other"):
            assert p.get_active_dm_lease("other", "test") is None
            for attempt in (
                lambda: peek_autonomy_merge(ev), lambda: ack_autonomy_merge(ev),
                lambda: p.get_active_dm_lease(uid), lambda: p.grant_dm_lease(uid, "Garden", "test"),
                lambda: p.revoke_dm_lease("other", "foreign"), lambda: log.log_run_start(),
                lambda: dispatcher.register_send("other", "heartbeat"), lambda: AISessionLogger("..\\outside"),
            ):
                try:
                    attempt()
                except Unsupported:
                    continue
                raise AssertionError("private history escaped its authorization")
        with caller(uid):
            assert p.get_active_dm_lease(uid, "test") is not None
            late = AISessionLogger("late")
            await asyncio.sleep(0)
        return report, late
    return report


async def exercise(side, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    if side == "native":
        sys.path.insert(0, str(root))
        from gsuid_core.utils.database import base_models as base
        from gsuid_core.ai_core.database import models, outbound
        from gsuid_core.ai_core.memory.database.preference import AIMemPreference
        from gsuid_core.ai_core.state_store.models import AIPersistentState

        assert base._db_type == "sqlite" and Path(base.db_url).resolve().is_relative_to(root)
        await base.init_database()
        try:
            async with base.engine.begin() as db:
                for model in (models.UserFavorability, outbound.OutboundAudit, AIPersistentState, AIMemPreference):
                    await db.run_sync(model.__table__.create, checkfirst=True)
            return await observe(None)
        finally:
            await base.engine.dispose()
    sys.path.insert(0, str(worker))
    from plugin_runtime import PluginRuntime
    from sayu_compat import install
    from service_settings import management_scope

    source, data = root / "plugins", root / "data"
    (source / "Garden").mkdir(parents=True)
    install("Garden", "", data, source_root=source)
    runtime = PluginRuntime(data)
    runtime.install(source, "Garden")
    try:
        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()
        report, late = await observe(runtime)
    finally:
        await runtime.stop()
    assert late._closed and late._file_path.is_file() and late._persist_task.done()
    return report


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
