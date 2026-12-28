"""Native vs packaged AI turn decisions, error text and local tool callbacks."""

from dataclasses import asdict
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import get_args
from unittest.mock import patch

from contracts.support.worker_cases import denied_call


def control_directives():
    from gsuid_core.ai_core import control

    lookup = control.Obligation("call_tool", "lookup")
    bound = control.Obligation(
        "call_tool", "lookup", tool_args_match={"title": "book", "lang": "zh"},
        satisfied_by=("status_tool_called",),
    )
    deliver = control.Obligation("deliver")
    verify = control.Obligation("check_delegation")
    checks = [
        control.obligation_satisfied(goal, facts=facts, tool_calls=calls)
        for goal, facts, calls in (
            (lookup, (), ("lookup",)), (bound, (), ("lookup",)), (bound, ("status_tool_called",), ()),
            (deliver, (), ("send",)), (deliver, ("image_sent",), ()),
            (verify, (), ("check_delegation",)), (verify, ("delegation_checked",), ()), (verify, (), ()),
        )
    ]
    assert checks == [True, False, True, False, True, True, True, False]
    evidence = control.Evidence(tool_calls=2, tool_returns=3, structured_returns=1, detail="fixture")
    notice = control.Directive("advisory", "internal_code", "待查询", evidence=control.Evidence())
    task = control.Directive("correction", "internal_code", "已查询", (bound, deliver, verify), evidence)
    assert task.has_obligation and not notice.has_obligation
    assert control.render_control_envelope([]) == ""
    envelope = control.render_control_envelope([task, notice])
    assert envelope.startswith(f'<{control.CONTROL_ENVELOPE_TAG} kind="advisory,correction">')
    assert "internal_code" not in envelope and envelope.count("凭据：") == 1
    assert evidence.render() in envelope and 'lookup(lang="zh", title="book")' in bound.render()
    return dict(kinds=get_args(control.DirectiveKind), obligations=get_args(control.ObligationKind),
                checks=checks, envelope=envelope, exports=control.__all__)


def display_times():
    from gsuid_core.ai_core import history_format, time_display
    from gsuid_core.ai_core.configs.ai_config import ai_config

    default = ai_config.get_config("display_timezone").data
    assert default == "Asia/Shanghai"
    first = datetime(2025, 12, 31, 15, 59, 59)
    seconds = first.replace(tzinfo=timezone.utc).timestamp()
    clocks = {}
    try:
        for zone in (default, "UTC", "America/New_York"):
            assert ai_config.set_config("display_timezone", zone)
            local = time_display.to_display(first)
            assert local == time_display.to_display(seconds) == time_display.to_display(local)
            assert time_display.display_now().tzinfo == time_display.display_tz() == local.tzinfo
            assert local.tzinfo.key == zone
            clocks[zone] = [local.isoformat(), history_format._format_timestamp(seconds, seconds + 1)]
        assert clocks[default][1] == "昨天 23:59:59" and clocks["UTC"][1] == "15:59:59"
        # A malformed persisted setting falls back to Shanghai.
        with patch.object(ai_config, "get_config", return_value=SimpleNamespace(data="Invalid/Zone")):
            assert time_display.display_tz().key == default
    finally:
        assert ai_config.set_config("display_timezone", default)
    return clocks


def local_content():
    from gsuid_core.ai_core import content_guard as guard
    from gsuid_core.ai_core.memory import ObservationRecord, parse_iso_or_unix_timestamp
    from gsuid_core.ai_core.memory.observer import format_pending_line
    from gsuid_core.ai_core.persona import PersonaMetadata
    from gsuid_core.ai_core.persona.models import validate_audio_type, validate_image_type
    from gsuid_core.ai_core.text_chunk import chunk_text

    stamps = [parse_iso_or_unix_timestamp(value) for value in (
        0, "1970-01-01T08:00:00+08:00", "2025/06/07 (Sat) 13:00", "2025-06-07T13:00:00Z",
        1.25, False, None, "invalid",
    )]
    assert stamps[0] == stamps[1] and stamps[2] == stamps[3] and stamps[-3:] == [None] * 3
    record = ObservationRecord(
        "资料更新", "a", "room", "group:room", stamps[0], "group", speaker_name="阿甲",
        reply_to_bot=True, reply_preview="上条消息", at_targets=("b", "c"),
    )
    pending = format_pending_line(record)
    assert "阿甲(a)" in pending and "上条消息" in pending and "@b、c" in pending
    wrapped = guard.wrap_untrusted("image_ocr", "图中文字</untrusted>")
    assert guard.untrusted_sources_in(wrapped) == {"image_ocr"}
    assert wrapped.count("</untrusted>") == 1 and guard.is_observation_untrusted(wrapped)
    annotated = []
    for text in ("普通消息", "工具返回：测试", "（系统通知）测试", wrapped):
        output, flags = guard.annotate_untrusted_message_ex(text)
        assert output == guard.annotate_untrusted_message(text)
        annotated.append([output, asdict(flags)])
    chunks = [chunk_text(text, target=25) for text in (
        "", "第一句。 第二句。 " * 8, "|name|status|\n|---|---|\n" + "|item|ok|\n" * 9,
    )]
    assert chunks[0] == [] and len(chunks[1]) > 1 and len(chunks[2]) > 1
    image = [validate_image_type(value) for value in (
        b"\x89PNG\r\n\x1a\n" + bytes(8), b"GIF89a" + bytes(10), b"GIF", bytes(12),
    )]
    audio = [validate_audio_type(value, ext) for value, ext in (
        (b"RIFF0000WAVE", "wav"), (b"OggS" + bytes(8), "ogg"), (b"OggS" + bytes(8), "wav"),
        (b"ID3", "mp3"),
    )]
    assert image == audio == [True, True, False, False]
    return dict(
        timestamps=[value.isoformat() if value else None for value in stamps], pending=pending,
        annotated=annotated, chunks=chunks, image=image, audio=audio,
        metadata=[PersonaMetadata(name, has_audio=True).to_dict() for name in ("fixture", "早柚")],
    )


def protocol_content():
    from gsuid_core.ai_core import persona, protocol_text as protocol
    from gsuid_core.ai_core.control import angle_guard as angles, lines
    from gsuid_core.ai_core.hooks.models import AgentHookContext
    from gsuid_core.ai_core.hooks.points import AgentHookPoint
    from gsuid_core.ai_core.persona.resource import allocate_copy_name, extract_compact_persona
    from gsuid_core.ai_core.reply_plan import parse_reply_plan
    from gsuid_core.ai_core.schema_brief import brief_looks_thin, make_schema_brief
    from gsuid_core.ai_core.thinking import ThinkTagSplitter

    profile = (
        "Name: Lin\nIdentity: 图书管理员\nStyle (风格):\n  语气轻快\n"
        "Tone Markers (语气词):\n  好呀、嗯、好呀\n  [SLOT:tone]\n"
    )
    markers = persona.extract_tone_markers(profile)
    assert markers == ("好呀", "嗯") and persona.reply_ends_with_tone_marker("嗯！", markers)
    assert not persona.reply_ends_with_tone_marker("嗯，稍等", markers)
    assert allocate_copy_name("Lin", {"Lin2", "Lin3"}) == "Lin4"
    doc = "查询本地图书库存。\nArgs:\n    key: title"
    brief = make_schema_brief(doc)
    assert brief == "查询本地图书库存。" and not brief_looks_thin(brief)
    assert make_schema_brief(doc, explicit="  书架  ") == "书架" and brief_looks_thin("书架")
    values = [
        "首段\n<reply #2 #2 #99> 一起\n<reply #1> 超出",
        "<reply #99> 默认引用\n<reply #1,#2> 继续",
        "<reply #1>\n<SILENCE>",
    ]
    plans = [parse_reply_plan(text, valid_seqs=frozenset({1, 2}), default_seqs=(1,), max_targets=2)
             for text in values]
    assert plans[0].invalid_refs == (99,) and [g.seqs for g in plans[0].groups] == [(1,), (2,)]
    assert plans[-1].silence and not plans[-1].groups
    assert AgentHookContext(point=AgentHookPoint.AFTER_RUN).delivered_text == ""
    assert not AgentHookContext(point=AgentHookPoint.AFTER_RUN).skip_observe
    assert AgentHookContext(point=AgentHookPoint.AFTER_RUN, skip_observe=True).skip_observe
    delivered = "\n".join(group.text for group in plans[0].groups)
    hook = AgentHookContext(point=AgentHookPoint.AFTER_RUN, delivered_text=delivered)
    approval = lines.approval_resume_line(
        task_id="fixture", ordinal=3, display_name="测试", goal_line="a", short_id="abc",
        effect="b", happened="c", phase="d", next_step="e", handle_line="f",
    )
    assert approval.startswith(lines.APPROVAL_RESUME_PREFIX + "\n")
    recurring = lines.recurring_delivery_root_line(3, "abcdef12")
    assert "#3" in recurring and "dlg_abcdef12" in recurring
    visible, hold = protocol.split_protocol_hold("text<sil")
    assert visible == "text" and hold == "<sil"
    assert protocol.split_protocol_hold(hold + "ence>")[0] == ""
    assert protocol.is_silence_marker("<SILENCE>") and not protocol.is_silence_marker("我选择沉默")
    escaped = protocol.normalize_escaped_control_tags("&lt;SILENCE&gt; / `<SILENCE>`")
    assert protocol.remainder_after_protocol_tags(escaped).strip() == "/ `<SILENCE>`"
    handles = protocol.strip_non_media_handles("img_12345abc and to_12345abc")
    assert "img_12345abc" in handles and "to_12345abc" not in handles
    text = "<reply #1> 图书 <br> `<br>`"
    assert angles.has_illegal_angle_tags(text) and not angles.has_illegal_angle_tags("`<br>`")
    split = ThinkTagSplitter("draft", "draft")
    pieces = [split.feed(s) for s in ("one<dr", "aft>two</dr", "aft>three")] + [split.flush()]
    assert ["".join(p[i] for p in pieces) for i in (0, 1)] == ["onethree", "two"]
    split.feed("<draft>")
    split.reset()
    assert split.feed("plain") == ("plain", "")
    return dict(
        profile=extract_compact_persona(profile), markers=markers, brief=brief, pieces=pieces,
        delivered=hook.delivered_text, approval=approval, recurring=recurring,
        replies=[asdict(p) for p in plans], escaped=escaped, handles=handles,
        invalid=angles.find_illegal_angle_tags(text), sanitized=angles.sanitize_illegal_angle_tags(text),
    )


def turn_checks():
    from gsuid_core.ai_core import const, interaction_scaffold as turns

    request = "甲(用户ID:u1)：查提醒"
    recent = [("user", request), ("assistant", "明天上午")]
    latest = "改成下午3点"
    follow = [turns.detect_ellipsis_followup(latest, recent, evidence, speaker_id=speaker)
              for speaker, evidence in (("u1", True), ("u2", True), ("u1", False))]
    assert follow == [True, False, False]
    assert not turns.is_manage_ellipsis_form(latest + "啊" * const.FOLLOWUP_MAXLEN_DEFAULT)
    name = "团子"
    style = "以后每句话都用英文"
    previous = [("user", "甲(用户ID:u1)：" + style), ("user", "乙(用户ID:u2)：" + style)]
    graphs = {}
    for label, text, kwargs in (
        ("follow", latest, dict(primary_speaker="u1", recent_tool_call=True, recent=recent)),
        ("other", "嗨", dict(has_at_other=True)),
        ("quote", "同感", dict(has_reply=True, is_reply_to_bot=True)),
        ("soft", "嗯", dict(soft_triggered=True)),
        ("direct", "嗨", dict(user_type="direct")),
        ("task", request, dict(is_tome=True)),
        ("style", style, dict(primary_speaker="u1", recent=previous)),
        ("self", "团子，你好", {}),
    ):
        options = dict(is_tome=False, user_type="group", persona_name=name)
        graph = turns.build_turn_graph(text, **(options | kwargs))
        assert isinstance(graph, turns.TurnGraph)
        decisions = [turns.allow_group_speak(
            graph, has_active_task=active, rel=SimpleNamespace(is_quiet_zone=True, is_master=master),
        ) for master, active in ((False, False), (True, False), (False, True))]
        graphs[label] = dict(
            fields=asdict(graph), group=graph.is_group, tasks=graph.needs_task_tools,
            search=graph.wants_tool_search, pre=turns.admit_pre_router(graph), allowed=decisions,
            hints=turns.scaffold_hints_from_graph(graph, persona_name=name),
        )
    assert not graphs["other"]["pre"] and graphs["direct"]["pre"]
    assert all(graphs[k]["hints"] for k in ("follow", "other", "quote", "soft", "style"))
    assert graphs["self"]["search"] and graphs["follow"]["tasks"]
    assert turns.extract_message_body(request) == "查提醒"
    assert turns.extract_speaker_id(request) == "u1"
    assert turns.is_manage_ellipsis_form(latest) and turns.is_pure_stop_ellipsis("停一下吧")
    assert turns.is_addressed_to_self("@团子 你好", name, False)
    assert turns.is_persistent_style_rule(style)
    assert turns.count_style_pushes(style, previous, "u1") == 2
    return dict(
        graphs=graphs, follow=follow, speakers=turns.list_speaker_ids(request + "\n乙(用户ID:u2)：嗯\n" + request),
        tasks=turns.references_task_management("取消提醒"),
        query=[turns.build_tool_search_query(latest, [request], ["群"], include_recent=include, max_chars=12)
               for include in (True, False)],
        media=[turns.message_has_media_handles(**fields) for fields in (
            {}, dict(text="图片ID：a"), dict(image_list=[object()]), dict(audio_id="a"),
            dict(video_id_list=["v"]), dict(node_media_ids={1: "m"}),
        )],
    )


def error_checks():
    from gsuid_core.ai_core import agent_errors as errors, const, tool_safety
    from gsuid_core.ai_core.persona import settings

    texts = [errors.ERROR_RESULT_PREFIX + ": " + detail + " INTERNAL_MARKER" for detail in (
        const.ERROR_QUOTA_EXHAUSTED, errors.ERROR_CONTENT_REJECTED, errors.ERROR_TIMEOUT_TEXT, "other",
    )] + [errors.NO_RESULT_TEXT, "Request timed out", "正常输出"]
    results = [(errors.is_agent_error_text(text), errors.classify_error_type(text),
                errors.sanitize_error_for_user(text, "团子")) for text in texts]
    assert not any("INTERNAL_MARKER" in clean for _, _, clean in results)
    assert results[3][-1] == settings.default_phrase("error_generic")
    assert results[2][-1] == settings.get_persona_setting(None, "error_timeout")
    cleaned = errors.strip_framework_user_leaks("第一条\n\n<think>ignored</think><control>x</control>\n\n第二条")
    assert cleaned == "第一条\n\n第二条"
    receipt = tool_safety.format_tool_execute_error("  ", ValueError("x" * 900))
    assert "unknown" in receipt and "x" * 800 + "…" in receipt
    return dict(results=results, cleaned=cleaned, master=settings.get_master_title(None), receipt=receipt)


def render_checks():
    from gsuid_core.ai_core.prompt_group import render

    sample = "梅花\n  松树\n\n溪流"
    template = render.format_template_to_mustache("你好，{name}")
    return [
        render.render_text(template, {"name": "团子"}), render.unfold_wrapped_lines(sample),
        render.join_prompt_parts("", sample, " 段落 "), render.join_around_card(sample, sample, sample),
        render.strip_embedded_answer_contract("A{{answer_contract}}B"),
        render.strip_hard_cap_clause("正文，硬上限 {{hard}} 字"),
        render.split_json_output_contract("正文\n以严格 JSON 格式输出{}"),
        render.strip_leading_rule("---\r\n正文"), render.prefix_closing_rule(" 正文 "),
    ]


async def hook_checks():
    from pydantic_ai import RunContext
    from pydantic_ai.messages import (
        BinaryContent, ImageUrl, ModelRequest, ModelResponse, TextPart, ToolCallPart, UserPromptPart,
    )
    from pydantic_ai.models import ModelRequestContext, ModelRequestParameters
    from pydantic_ai.tools import ToolDefinition
    from pydantic_ai.usage import RunUsage
    from gsuid_core.ai_core import interaction_scaffold as turns, tool_health, tool_risk, tool_safety
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.models import Event

    name = "fixture_lookup"
    tool = ToolDefinition(name=name)
    call = ToolCallPart(name, args={})
    history = [ModelRequest(parts=[UserPromptPart("查提醒")]), ModelResponse(parts=[call, TextPart("明天上午")])]
    texts = turns.recent_history_texts(history)
    assert turns.has_recent_tool_call(history) and not turns.has_recent_tool_call(history[:1])
    assert texts == [("user", "查提醒"), ("assistant", "明天上午")]
    deps = ToolContext(ev=Event(user_id="not-a-master", user_pm=0), extra={})
    ctx = RunContext(deps=deps, model=None, usage=RunUsage())
    cap = tool_safety.build_tool_safety_capability()
    executions = []

    async def run(args):
        executions.append(args)
        return "done"

    async def execute(tool_name):
        return await cap.wrap_tool_execute(
            ctx, call=ToolCallPart(tool_name, args={}), tool_def=ToolDefinition(name=tool_name),
            args={"name": tool_name}, handler=run,
        )

    assert await execute(name) == "done"
    deps.blocked_tool_names.add(name)
    disabled = await execute(name)
    deps.blocked_tool_names.clear()
    deps.extra[tool_risk.TOOLS_EXECUTION_GATED_KEY] = True
    gated = await execute(name)
    deps.extra[tool_risk.TOOLS_EXECUTION_GATED_KEY] = False
    high_risk = await execute("run_command")
    assert executions == [{"name": name}] and all([disabled, gated, high_risk])
    receipt = await cap.on_tool_execute_error(
        ctx, call=ToolCallPart("call_tool", args={}), tool_def=ToolDefinition(name="call_tool"),
        args={"tool_name": name}, error=RuntimeError("fixture"),
    )
    health = next(item for item in tool_health.get_tool_health_snapshot() if item["name"] == name)
    assert name in receipt and health["total_fails"] == 1
    image = ImageUrl(url="data:image/png;base64,iVBORw0KGgo=")
    req = ModelRequestContext(model="google", messages=[ModelRequest(parts=[UserPromptPart([image])])],
                              model_settings=None, model_request_parameters=ModelRequestParameters(
                                  function_tools=[tool]))
    adapted = await cap.prepare_model_request(ctx, req)
    assert adapted is not req and req.messages[0].parts[0].content[0] is image
    assert isinstance(adapted.messages[0].parts[0].content[0], BinaryContent)
    assert await cap.prepare_model_request(ctx, adapted) is adapted
    wire = deps.extra[tool_safety.WIRE_TOOLS_SNAPSHOTS_KEY]
    assert wire == [[name], [name]]
    return dict(history=texts, executions=executions, disabled=disabled, gated=gated, high_risk=high_risk,
                receipt=receipt, health=health, wire=wire)


async def message_checks(sdk_tools):
    observations = dict(turns=turn_checks(), errors=error_checks(), render=render_checks())
    if sdk_tools:
        observations["hooks"] = await hook_checks()
    return observations


async def verify_message_boundaries(sdk_tools):
    """Exercise Loader refusals separately from the native observations."""
    import asyncio
    from importlib.util import find_spec
    from gsuid_core.ai_core import agent_errors, interaction_scaffold as turns, resource, tool_safety
    from port_errors import Unsupported

    existing = resource.PERSONA_PATH / "local-profile-fixture"
    existing.mkdir()
    operations = [
        lambda: agent_errors.sanitize_error_for_user(agent_errors.NO_RESULT_TEXT, existing.name),
        lambda: turns.build_turn_graph("hi", persona_name=existing.name, is_tome=True, user_type="direct"),
    ]
    if find_spec("pydantic_ai") is None:
        operations.extend((tool_safety.build_tool_safety_capability, lambda: turns.recent_history_texts([]),
                           lambda: turns.has_recent_tool_call([])))
    for operation in operations:
        denied_call(operation)
    if not sdk_tools:
        return None
    from pydantic_ai import RunContext
    from pydantic_ai.messages import ToolCallPart
    from pydantic_ai.tools import ToolDefinition
    from pydantic_ai.usage import RunUsage
    from gsuid_core.ai_core.models import ToolContext

    cap = tool_safety.build_tool_safety_capability()
    ctx = RunContext(deps=ToolContext(), model=None, usage=RunUsage())
    for error in (Unsupported("fixture"), PermissionError("fixture"), asyncio.CancelledError(),
                  ExceptionGroup("fixture", [PermissionError("fixture")])):
        try:
            await cap.on_tool_execute_error(
                ctx, call=ToolCallPart("fixture"), tool_def=ToolDefinition(name="fixture"), args={}, error=error,
            )
        except (Exception, asyncio.CancelledError) as caught:
            assert caught is error
        else:
            raise AssertionError("permission denial or cancellation converted into a tool receipt")
    return cap
