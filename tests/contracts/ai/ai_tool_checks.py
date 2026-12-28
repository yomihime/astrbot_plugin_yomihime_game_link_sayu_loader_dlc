"""Exercise plugin-supplied tools in the current process, without a model or server."""

import asyncio
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import re
from types import SimpleNamespace
from unittest.mock import patch


async def guarded_calls():
    from gsuid_core.ai_core import delivery, register, tool_health
    from gsuid_core.ai_core.evidence import capture
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.models import Event, Message

    sent, calls = [], []

    class Sink:
        async def send(self, message):
            sent.append(message.data if isinstance(message, Message) else message.hex())

    deps = ToolContext(bot=Sink(), ev=Event(user_id="requester", text="query"))
    ctx = SimpleNamespace(deps=deps)

    async def gate(data: ToolContext, source: Event, bot, ctx, required):
        assert data is deps and source is deps.ev and bot is deps.bot and ctx.deps is deps
        return source.user_id == required, "denied"

    async def body():
        calls.append("body")
        return {"原样": [1, 2]}

    async def with_ctx(run):
        assert run is ctx
        calls.append("ctx")
        return Message("text", "written")

    guarded = register.execute_guarded_tool
    token = capture.reset_evidence_mark()
    try:
        denied = await guarded("fixture", ctx, body, check_func=gate, check_kwargs={"required": "other"})
        assert denied == "denied" and not calls
        assert capture.current_evidence_mark().outcome_hint == "error"
    finally:
        denied_mark = capture.take_evidence_mark(token)
    assert capture.current_evidence_mark() is None
    allowed = await guarded("fixture", ctx, body, check_func=gate, check_kwargs={"required": "requester"})
    assert allowed == '{"原样": [1, 2]}'
    message = await guarded("fixture", ctx, body, call_with_ctx=with_ctx, timeout=None)
    assert sent == ["written"] and calls == ["body", "ctx"]

    async def output(value):
        return value

    raw = await guarded("raw", ctx, lambda: output(b"raw"), raw_passthrough=True)
    assert raw == b"raw" and sent == ["written"]
    blob = await guarded("blob", ctx, lambda: output(b"chunk"))
    assert sent == ["written", b"chunk".hex()]
    no_bot = await delivery.handle_tool_result(None, Message("text", "offline"))
    assert "未发送" in no_bot
    silent = await guarded("empty", ctx, lambda: output(None))
    shortened = await delivery.handle_tool_result(None, "abcdef", max_length=2)
    page = await delivery.handle_tool_result(None, "【读窗口】abcdef", max_length=2)
    assert shortened.startswith("ab\n") and page.endswith("abcdef")
    deps.allow_user_outbound = False
    background = await guarded("inline", ctx, body, background=True)
    assert background == allowed

    async def inner_timeout():
        raise TimeoutError("fixture")

    inner = await guarded("inner", ctx, inner_timeout)
    assert "fixture" in inner
    timed = await guarded("wait", ctx, lambda: asyncio.sleep(10), timeout=0.01)
    assert "执行超时" in timed
    for _ in range(3):
        assert await guarded("broken", ctx, lambda: output("❌ bad")) == "❌ bad"
    assert tool_health.is_tool_frozen("broken")
    frozen = [await guarded("broken", ctx, body) for _ in range(2)]
    assert all("暂时熔断" in item for item in frozen)
    assert calls == ["body", "ctx", "body"]
    assert await guarded("broken", ctx, body, track_health=False) == allowed
    return dict(
        denied=denied, mark=asdict(denied_mark), allowed=allowed, message=message, silent=silent,
        raw=raw.hex(), blob=re.sub(r"img_[0-9a-f]{16}", "img_ID", blob), sent=sent,
        no_bot=no_bot, shortened=shortened, page=page, inner=inner, timed=timed, frozen=frozen,
        health=tool_health.get_tool_health_snapshot(), calls=calls,
    )


def access_and_mentions():
    from gsuid_core.ai_core import delivery, outbound, tool_risk as risk, utils
    from gsuid_core.ai_core.agent_node import AgentNode
    from gsuid_core.ai_core.buildin_tools import visibility
    from gsuid_core.ai_core.control import outbound_detectors as detectors
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.models import Event

    ev = Event(group_id="room", user_id="user42", sender={"nickname": "小白"})
    admin = Event(user_id="not-a-master", user_pm=0)
    run = SimpleNamespace(deps=ToolContext(ev=ev), messages=[])
    assert not risk.check_pm(ev)[0] and risk.check_pm(admin)[0]
    assert not risk.event_is_master(admin) and not risk.check_high_risk_operator(admin)[0]
    assert not risk.visible_to_master_operator(run) and not visibility.visible_to_admin(run)
    node = AgentNode("task", "Task", "Task", tool_names=["run_command"])
    assert risk.node_requires_master(node)
    assert risk.refuse_master_only_node(admin, node)
    tools = [SimpleNamespace(name=name) for name in ("run_skill_script", "read")]
    assert risk.strip_high_risk_tools(tools, admin) == tools[1:]
    assert not visibility.context_has_url(run)
    run.messages.append("https://example.invalid/no-request")
    assert visibility.context_has_url(run)
    run.deps.extra["memory_intent"] = "timeline_order"
    assert visibility.visible_when_timeline_query(run)
    run.deps.extra[visibility.MODEL_DECLARES_VIDEO_KEY] = False
    ev.video_id = "video"
    assert not visibility.context_has_video(run)
    visibility.mark_find_tools_recalled(run.deps, "read_video")
    assert visibility.context_has_video(run)
    names = delivery.mention_names_in_text("群友(用户ID:user21)")
    names.update(delivery.mention_names_from_event(ev))
    text = outbound.rewrite_cq_at("＜@小白＞ <@群友> [CQ:at,qq=300] <@未知> @nobody")
    rewritten = delivery.rewrite_nickname_mentions(text, names, already_at="user21")
    assert rewritten.split() == ["<@user42>", "<@300>", "@nobody"]
    assert outbound.proactive_directed_target(ev, rewritten) == "user42"
    assert not outbound.proactive_directed_target(ev, "@user42")
    extra = {}
    outbound.remember_outbound_topic(extra, "任务#9「[CQ:at,qq=300] 主题」")
    assert outbound.topic_from_extra(extra) == "主题"
    packed = delivery.pack_outbound_bubbles(["one", "", "two", "three"], 2)
    assert packed == ["one", "two\n\nthree"]
    hit = detectors.inspect_outbound_ooc("Traceback (most recent call last):\nValueError: sample")
    assert hit and detectors.ooc_rule_for(hit.category)
    return dict(
        denied=risk.refuse_master_only_node(None, node), check=risk.check_pm(ev),
        names=names, rewritten=rewritten, packed=packed, extra=extra, warning=detectors.build_ooc_warning(hit),
        clean=utils.sanitize_display_name("\u200b\u3164", "125678"),
        meme=delivery.extract_pure_meme_query("<meme: 开心，笑>"),
    )


async def local_builtins():
    from gsuid_core.ai_core.buildin_tools import _get_current_date, get_current_date, render_chart_spec
    from gsuid_core.ai_core.buildin_tools.chart_svg import resolve_chart_placeholders

    with patch("gsuid_core.ai_core.buildin_tools.get_time.display_now",
               return_value=datetime(2025, 5, 6, 7, 8, 9, tzinfo=timezone.utc)):
        dates = [await get_current_date(), await _get_current_date("%Y-%m-%d"),
                 await _get_current_date("%Y-%m-%d %H:%M", timezone="BJT", base_time="2026-12-19 16:00 PST"),
                 await get_current_date("%Y-%m-%d %H:%M", timezone="JST", from_timezone="UTC",
                                        base_time="2026-10-20 12:30", offset_hours=0.5),
                 await get_current_date(base_time="invalid"), await get_current_date(timezone="UnknownZone"),
                 await get_current_date(offset_hours=float("inf"))]
    assert dates[1:4] == ["2025-05-06", "2026-12-20 08:00", "2026-10-20 22:00"]
    assert all(dates[4:]) and "未知" in dates[5] and "超出" in dates[6]
    rows = [{"label": "A", "value": -2}, {"label": "B", "value": 4}]
    rendered = await render_chart_spec(None, "bar", data=rows, signed=True, title="A & B")
    header, svg = rendered.split("\n", 1)
    token = re.search("chart_[0-9a-f]{8}", header).group()
    assert svg.startswith("<svg") and resolve_chart_placeholders("{{" + token + "}}") == svg
    return dict(dates=dates, chart=hashlib.sha256(svg.encode()).hexdigest(),
                invalid=await render_chart_spec(None, "bar"))


def output_checks():
    from gsuid_core.ai_core import output_gate as gate
    from gsuid_core.ai_core.agent_run import speech_policy as speech
    from gsuid_core.ai_core.control.directive import GateDecision, reason_text
    from gsuid_core.ai_core.mcp import pii

    extra = {"turn_id": "1"}
    gate.begin_response_batch(extra)
    sample = "测试号码 13000000000"
    private = gate.pre_send_gate(sample, extra)
    group = gate.pre_send_gate(sample, extra, is_group=True)
    assert private.decision is GateDecision.ALLOW and not private.send_text
    assert group.send_text == pii.mask_pii(sample) == "测试号码 130********"
    dump = "Traceback (most recent call last):\nValueError: fixture"
    blocked = [gate.pre_send_gate(dump, extra, channel=channel) for channel in ("main", "tool")]
    assert all(res.decision is GateDecision.REWRITE and not res.send_text for res in blocked)
    assert blocked[0].defer_ooc and not blocked[1].defer_ooc
    gate.mark_ooc_reminded(extra)
    assert gate.ooc_reminder_delivered(extra)
    extra["turn_id"] = "2"
    assert not gate.ooc_reminder_delivered(extra)
    policy = speech.resolve_speech_policy(is_framework=False, fake_done_retry=True, is_status_inquiry=False,
                                          has_active_task=False, user_text="query")
    context = speech.SpeechContext(policy)
    assert speech.evaluate_speech_policy(context, "answer")[0]
    nudge = gate.pre_send_gate("answer", extra, speech_ctx=context)
    assert nudge.decision is GateDecision.REWRITE and nudge.policy == "speech_policy"
    assert not gate.is_fused(extra)
    gate.set_fused(extra, "ooc")
    assert gate.is_fused(extra) and not gate.is_fused({})
    for uid in ("a", "b"):
        speech.note_async_dispatch_user(extra, uid)
    speech.note_user_replied(extra, "a")
    assert speech.turn_needs_async_ack(extra)
    speech.note_user_replied(extra, "b")
    assert not speech.turn_needs_async_ack(extra)
    return dict(group=asdict(group), blocked=[asdict(res) for res in blocked],
                nudge=reason_text(nudge.detail), policy=policy, hits=pii.pii_hits(sample))


async def sdk_dispatch():
    from pydantic_ai import RunContext, ToolReturn
    from pydantic_ai.usage import RunUsage
    from pydantic_ai.messages import UserPromptPart, SystemPromptPart
    from fixture.tools import tool
    from gsuid_core.ai_core import register
    from gsuid_core.ai_core.buildin_tools import call_tool
    from gsuid_core.ai_core.buildin_tools.call_tool import (
        EPHEMERAL_TOOLS_EXTRA_KEY, bind_run_context_caller, format_compact_tool_schema, is_call_tool_allowed,
    )
    from gsuid_core.ai_core.evidence import capture
    from gsuid_core.ai_core.models import ToolBase, ToolContext
    from gsuid_core.ai_core.mcp.pii import apply_context_mask
    from gsuid_core.models import Event

    assert register.find_tool_base("lookup") is None
    parts = [SystemPromptPart("local"), UserPromptPart("13000000000")]
    masked = apply_context_mask(parts, is_group=True)
    assert masked[0] is parts[0] and masked[1].content == "130********" and parts[1].content == "13000000000"
    events = {seq: Event(user_id=uid, text="original", group_id="room") for seq, uid in ((2, "A"), (4, "B"))}
    calls = []
    deps = ToolContext(ev=events[2], events_by_seq=events, extra={
        EPHEMERAL_TOOLS_EXTRA_KEY: {"lookup": tool}, "calls": calls,
    })
    ctx = RunContext(deps=deps, model=None, usage=RunUsage())
    singleton = RunContext(deps=ToolContext(ev=events[2]), model=None, usage=RunUsage())
    current, reason = bind_run_context_caller(singleton, source_seq=1)
    assert not reason and current.deps.ev.user_id == events[2].user_id
    invalid, reason = bind_run_context_caller(singleton, source_seq=2)
    assert invalid is None and reason
    neutral, reason = bind_run_context_caller(ctx, neutral_group_fallback=True)
    assert not reason and neutral.deps.ev.user_id == "__group_shared__" and neutral.deps.ev.user_pm == 6
    assert "multi_speaker_unscoped" not in deps.extra
    tb = ToolBase("lookup", "Look up", "fixture", tool, category="common", pm_resolver=lambda: 2,
                  capability_domain="report", covers=["quarterly reports"])
    assert is_call_tool_allowed(tb, deps) == (True, "") and tb.effective_pm() == 2
    schema = format_compact_tool_schema(tb)
    assert "count" in schema and "report" in schema
    mark = capture.reset_evidence_mark()
    try:
        denials = [
            await call_tool(ctx, "lookup"), await call_tool(ctx, "lookup", source_seq=1),
            await call_tool(ctx, "lookup", source_seq=4, act_as_user_id="A"),
            await call_tool(ctx, "lookup", source_seq=4),
            await call_tool(ctx, "run_command", source_seq=4),
        ]
        assert capture.current_evidence_mark().outcome_hint == "error"
    finally:
        capture.take_evidence_mark(mark)
    deps.extra["visible"] = True
    denials.extend([await call_tool(ctx, "lookup", args, source_seq=4) for args in ("[]", {"count": "bad"})])
    deps.blocked_tool_names.add("lookup")
    denials.append(await call_tool(ctx, "lookup", {"count": 2}, source_seq=4))
    deps.blocked_tool_names.clear()
    deps.allow_user_outbound = False
    deps.extra["exposed_tool_names"] = ["unrelated"]
    denials.append(await call_tool(ctx, "lookup", {"count": 2}, source_seq=4))
    assert not calls and all(isinstance(reason, str) and reason for reason in denials)
    deps.dynamic_tool_names.add("lookup")
    result = await call_tool(ctx, "lookup", '{"count":"2"}', source_seq=4, at_user_id="<@target>")
    assert isinstance(result, ToolReturn) and result.return_value == "report x2"
    assert calls == [["lookup", "B", "target", 2, "report"]]
    assert events[4].text == "original" and not events[4].at
    assert capture.current_evidence_mark() is None
    # The public registry is a live mapping even when @ai_tools skips auto-registration.
    # A registered tool wins over the per-turn lookup and gets its own check_func.
    deps.allow_user_outbound = True
    tb.check_func = lambda ev: (ev.user_id == "A", "wrong speaker")
    register.get_registered_tools().setdefault("common", {})[tb.name] = tb
    try:
        assert register.find_tool_base("lookup") is tb and register.get_family_members(tb.name) == [tb]
        assert register.main_persona_roster_ok(tb)
        family = register.format_capability_family_overview()
        assert "quarterly reports" in family and "quarterly reports" in tb.retrieval_text
        denied = await call_tool(ctx, "lookup", {"count": 3}, source_seq=4)
        assert denied == "wrong speaker" and len(calls) == 1
        other = await call_tool(ctx, "lookup", {"count": 5, "title": "ok"}, source_seq=2)
        assert other.return_value == "ok x5" and calls[-1][1] == "A"
    finally:
        assert register.unregister_tools_of_plugin("fixture") == 1
    deps.extra.pop(EPHEMERAL_TOOLS_EXTRA_KEY)
    assert not register.unregister_tool(tb.name) and register.find_tool_base(tb.name) is None
    return dict(schema=schema, masked=masked[1].content, denied=denials, calls=calls,
                result=result.return_value, content=result.content,
                family=family, check=denied, lookup=other.return_value)


async def callback_checks():
    from gsuid_core.ai_core import mcp, register
    from gsuid_core.ai_core.mcp import server
    from gsuid_core.ai_core.models import ToolBase
    from gsuid_core.models import Event

    calls = []

    @register.on_ai_register
    def deferred():
        calls.append("deferred")

    register.on_ai_register(deferred)
    owner = deferred.__module__
    assert register.has_pending_ai_register_hooks(owner)
    assert await register.run_ai_register_hooks(owner) == 0 and not calls
    assert register.unregister_ai_register_hooks_of_plugin(owner) == 1
    assert not register.has_pending_ai_register_hooks(owner)

    async def verify(value):
        return {"user_id": "fixture"} if value == "fixture" else None

    def enrich(event):
        event.group_id = "local"

    def select(name, category, tb):
        return name == tb.name and category == "common"

    for _ in range(2):
        mcp.register_mcp_token_verifier(verify)
        mcp.register_mcp_event_enricher(enrich)
        mcp.register_mcp_export_filter(select)
    assert server._mcp_token_verifiers == [verify] and server._mcp_event_enrichers == [enrich]
    assert server._mcp_export_filters == [select]
    ev = Event()
    server._mcp_event_enrichers[0](ev)
    assert ev.group_id == "local"
    assert await server._mcp_token_verifiers[0]("other") is None
    tb = ToolBase("example", "Local", "fixture", None)
    filtered = [server._should_export_tool(tb.name, category, tb) for category in ("common", "meta")]
    assert filtered == [True, False]
    mcp.unregister_mcp_export_filter(select)
    mcp.unregister_mcp_event_enricher(enrich)
    mcp.unregister_mcp_token_verifier(verify)
    assert not server._mcp_token_verifiers and not server._mcp_event_enrichers
    assert server._should_export_tool("other", "meta", tb)
    return dict(filtered=filtered, group=ev.group_id, deferred=calls,
                counts=[mcp.get_mcp_exported_tool_count(), mcp.get_mcp_trigger_count()])


async def tool_checks(sdk_tools):
    checks = dict(guarded=await guarded_calls(), access=access_and_mentions(), builtins=await local_builtins(),
                  callbacks=await callback_checks(), output=output_checks())
    if sdk_tools:
        checks["sdk"] = await sdk_dispatch()
    return checks


async def verify_tool_shutdown(runtime, sdk_tools):
    """Loader-specific ownership, refusal and late completion checks."""
    from contracts.ai.ai_extension_checks import verify_extension_boundaries
    from contracts.ai.ai_agent_checks import verify_agent_boundaries
    from gsuid_core.ai_core import hooks, mcp, register
    from contracts.ai.ai_message_checks import verify_message_boundaries
    from gsuid_core.ai_core import agent_errors, interaction_scaffold
    from gsuid_core.ai_core.buildin_tools import render_chart_spec
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.bot import Bot
    from gsuid_core.models import Event, Message
    from port_errors import Unsupported
    from target_transport import command_reply

    guarded = register.execute_guarded_tool
    capability = await verify_message_boundaries(sdk_tools)
    check_extensions = await verify_extension_boundaries()
    check_agents = await verify_agent_boundaries()
    event = Event(user_id="caller", group_id="local", user_type="group", bot_id="example", msg_id="m")
    bot = Bot(None, event)
    ctx = SimpleNamespace(deps=ToolContext(bot=bot, ev=event))

    async def body():
        await bot.send("first")
        return Message("text", "second")

    for level in ("user", "master"):
        try:
            await guarded("local", ctx, body, approval=level)
        except Unsupported:
            continue
        raise AssertionError("tool approval bypassed")
    assert not bot.messages
    with command_reply(dict(conversation_kind="group", actor_id="caller", group_id="local",
                            adapter_id="example", message_id="m"), ordered=True) as route:
        bot._reply_route = route
        await guarded("local", ctx, body)
        assert route.frames == [[{"text": "first"}], [{"text": "second"}]]
        assert "执行超时" in await guarded("late", ctx, lambda: asyncio.sleep(30), timeout=0.01)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def slow_check():
        entered.set()
        await resume.wait()
        return True, ""

    register.on_ai_register(body)
    hooks.on_agent_hook(hooks.AgentHookPoint.AFTER_CONTEXT)(body)
    mcp.register_mcp_event_enricher(body)
    pending = asyncio.create_task(guarded("after-stop", ctx, body, check_func=slow_check))
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        await runtime.stop()
    finally:
        resume.set()
    assert not register._AI_REGISTER_HOOKS and not hooks.registry._REGISTRY
    assert not mcp.server._mcp_event_enrichers
    await check_extensions()
    await check_agents()
    for operation in (agent_errors.is_agent_error_text, interaction_scaffold.extract_message_body):
        try:
            operation("late")
        except Unsupported:
            continue
        raise AssertionError("retired message callback accepted")
    if capability:
        try:
            await capability.prepare_model_request(ctx, None)
        except Unsupported:
            pass
        else:
            raise AssertionError("retired SDK callback accepted")
    for operation in (pending, guarded("old", ctx, body), render_chart_spec(None, "line")):
        try:
            await operation
        except Unsupported:
            continue
        raise AssertionError("retired callback accepted")
