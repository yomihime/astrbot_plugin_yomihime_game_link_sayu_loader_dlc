"""Native vs packaged AI turn decisions, error text and local tool callbacks."""

from dataclasses import asdict
from types import SimpleNamespace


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
        try:
            operation()
        except Unsupported:
            continue
        raise AssertionError("unavailable persona or SDK operation accepted")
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
