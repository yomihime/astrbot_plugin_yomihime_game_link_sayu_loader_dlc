"""Compare native turn decisions, tool receipts and command replies offline."""

from contextlib import AsyncExitStack
from dataclasses import asdict
from datetime import datetime
import json
from pathlib import Path
import sys
from unittest import TestCase

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.ai.ai_planning_contract import native_database  # noqa: E402
from contracts.ai.ai_proactive_contract import event  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


def probes(script="tests/contracts/ai/ai_turns_contract.py"):
    return (
        ("ai_core.turn_pipeline", script, (
            "evaluate_budget check_budget_gate apply_absolute_length_guard apply_summary_guard "
            "injected_clock_date_label current_time_line stamp_current_time classify_run_result "
            "deliver_run_result recent_report_titles prev_turn_used_tools stale_request"
        )),
        ("ai_core.agent_run.support", script, (
            "absorb_run_image_delivered deliver_and_record_main_text usage_limit_return_payload "
            "result_silence_reason collect_run_thinking request_limit_for wall_clock_budget_action "
            "prune_stale_capability_images fold_stale_capability_tool_returns iter_wrap_due "
            "add_response_usage log_output_block_on_session record_output_block format_salvage_tool_entry "
            "record_run_tool_output"
        )),
        ("ai_core.agent_run.guards", script, (
            "DeliveryGuard.process_gated_text_part DeliveryGuard.filter_text_pre_gate "
            "ToolCircuitBreaker.process_tool_returns"
        )),
    )


async def budget(ev, loader):
    from gsuid_core.ai_core import turn_pipeline as p
    from gsuid_core.ai_core.budget import budget_manager
    from gsuid_core.ai_core.budget.config import budget_config
    from gsuid_core.ai_core.budget.models import AIBudgetRule

    assert budget_config.set_config("enable", True)
    await AIBudgetRule.create(scope_type="user", scope_id=ev.user_id, limit_day=10)
    budget_manager.invalidate()
    assert await p.check_budget_gate(None, ev)
    await budget_manager.record_usage_scope("", ev.user_id, ev.bot_id, ev.session_id, 7, 5, 0, 0)
    result = await p.evaluate_budget(ev)
    assert not result.allowed and not await p.check_budget_gate(None, ev)
    if loader:
        from port_errors import Unsupported

        for field in ("group_id", "user_id", "bot_id"):
            foreign = event()
            setattr(foreign, field, "other")
            with TestCase().assertRaises(Unsupported):
                await p.check_budget_gate(None, foreign)
    return [result.block_scope_label, result.block_window.used]


async def inputs(loader):
    from gsuid_core.ai_core import turn_pipeline as p
    from gsuid_core.ai_core.agent_run import support as s
    from pydantic_ai.messages import ImageUrl, ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart, UserPromptPart

    ev, messages = event(), ["question"]
    now = datetime(2024, 2, 29, 10, 20, 30)
    p.stamp_current_time(messages, now)
    assert messages[0].endswith(p.current_time_line(now))
    await p.apply_summary_guard(ev, messages)
    value = p.apply_absolute_length_guard(ev, "甲" * 60001)
    assert value == ev.raw_text and len(value) > 60000
    if loader:
        from port_errors import Unsupported

        with TestCase().assertRaises(Unsupported):
            await p.apply_summary_guard(ev, messages)
    assert p.stale_request(0, 1, event=ev) and not p.stale_request(0, 1, event=ev, is_framework_injection=True)
    hist = [
        ModelRequest(parts=[UserPromptPart("用户ID:101 question")]),
        ModelResponse(parts=[ToolCallPart("local", {})], metadata={"sent_reports": ["report"]}),
    ]
    assert p.prev_turn_used_tools(hist, current_user_id="101") and not p.prev_turn_used_tools(hist, current_user_id="2")
    images = [ModelRequest(parts=[UserPromptPart([ImageUrl(url="https://example.invalid/p")])]) for _ in range(5)]
    assert s.prune_stale_capability_images(images) == 3
    part = ToolReturnPart("local", "x" * 160001)
    assert s.fold_stale_capability_tool_returns([ModelRequest(parts=[part]), *hist], keep_tail=1) == 1
    actions = [s.wall_clock_budget_action(wall_clock_budget=10, elapsed_sec=t, requests_started=3,
                                          nudge_request=n, create_by="CapabilityAgent", output_tokens=tokens)
               for t, n, tokens in ((1, 0, 0), (10, 0, 0), (10, 1, 0), (2, 0, 200000), (2, 1, 200000))]
    assert actions == ["ok", "nudge", "hard_stop", "token_nudge", "token_hard_stop"]
    assert s.iter_wrap_due(requests_started=3, request_limit=4, return_mode="return", create_by="CapabilityAgent",
                           already_nudged=False)
    outputs = []
    for i in range(10):
        s.record_run_tool_output(outputs, str(i), "a" * 3000)
    assert len(outputs) == 8 and outputs[-1] == s.format_salvage_tool_entry("9", "a" * 3000)
    return [messages, p.injected_clock_date_label(now), value[60000:], p.recent_report_titles(hist),
            images[1].parts[0].content, part.content[500:-200], s.collect_run_thinking(["b" * 2001, "end"])[:10],
            s.request_limit_for("Chat", 2), s.request_limit_for("CapabilityAgent"), outputs[0][:3],
            s.result_silence_reason("<SILENCE>", existing="", blocked=""),
            s.usage_limit_return_payload(create_by="CapabilityAgent", is_subagent=True, delegated_render=False,
                                         image_sent=False, token_budget_exceeded=True)]


async def receipts(ev, runtime):
    from contracts.ai.ai_content_cases import ReplySink, command
    from gsuid_core.ai_core import turn_pipeline as p, outbound
    from gsuid_core.ai_core.agent_run import DeliveryGuard, ToolCircuitBreaker, RunOnceState, support as s
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.ai_core.session_logger import AISessionLogger
    from pydantic_ai.messages import ModelRequest, ToolReturnPart

    st = RunOnceState("query", None, ev, None, [], "return", None, None, False, False, False, False, None, False)
    st.context = ToolContext(ev=ev)
    s.add_response_usage(st, input_tokens=5, output_tokens=2, cache_read_tokens=1, cache_write_tokens=0,
                         response_model="local")
    assert st.usage_requests == 1 and st.model_name == "local"
    log = AISessionLogger(ev.session_id, create_by="Chat")
    sent, order, skipped, trace = set(), [], [], []
    try:
        s.log_output_block_on_session(ev.session_id, "test", "unused")
        for _ in range(2):
            s.record_output_block(st, log, "test", "hidden")
        request = ModelRequest(parts=[ToolReturnPart("lookup", "❌ failed") for _ in range(4)]
                               + [ToolReturnPart("schedule_task", "ok")])
        args = dict(create_by="CapabilityAgent", session_id=ev.session_id, persona_name=None,
                    session_logger=log, emit_trace=lambda *x: trace.append(x))
        summary = await ToolCircuitBreaker.process_tool_returns(st, request, **args)
        assert st.total_tool_failures == 1 and summary.tripped_tools == ("lookup",) and st.effectual_mutate
        assert len(trace) == 5 and len(st.run_tool_outputs) == 5
        if runtime:
            from port_errors import Unsupported

            with TestCase().assertRaises(Unsupported):
                await ToolCircuitBreaker.process_tool_returns(st, request, **(args | {"session_id": "other"}))
        assert DeliveryGuard.filter_text_pre_gate(st, "<SILENCE>", run_sent_texts=sent, session_logger=log,
                                                discard_preview=skipped.append) is None
        sink = ReplySink()
        with command(ev, sink, runtime) as bot:
            async def send(text, at):
                return await s.deliver_and_record_main_text(bot, text, st=st, sent_texts=sent,
                                                            sent_order=order, at_user_id=at)

            st.bot, st.return_mode = bot, "by_bot"
            await p.deliver_run_result(bot, ev, "<SILENCE>", result_text="<SILENCE>", is_silence=True,
                                       is_error=False, intent="chat")
            assert not await send("<SILENCE>", None) and not order
            await DeliveryGuard.process_gated_text_part(
                st, "The garden is ready", speech_ctx=None, ab_attempt_counted=False, session_logger=log,
                run_sent_texts=sent, run_sent_order=order, resp_unsent=[], discard_preview=skipped.append,
                try_send_gated=send,
            )
            assert order == ["The garden is ready"] and st.main_channel_sends == len(sink.frames) == 1
            if runtime:
                with TestCase().assertRaises(Unsupported):
                    await send("private", "another")
                assert st.main_channel_sends == len(sink.frames) == 1
        results = ReplySink()
        with command(ev, results, runtime) as bot:
            text, silent, error = p.classify_run_result(order[0])
            await p.deliver_run_result(bot, ev, text, result_text=text, is_silence=silent, is_error=error, intent="chat")
            assert results.frames == sink.frames
            text, silent, error = p.classify_run_result(f"{p.ERROR_RESULT_PREFIX}: private-detail {p.ERROR_QUOTA_EXHAUSTED}")
            for _ in range(2):
                await p.deliver_run_result(bot, ev, text, result_text=text, is_silence=silent, is_error=error,
                                           intent="chat")
            assert len(results.frames) == 2 and results.frames[1][1]["skip_ai_history"]
            assert "private-detail" not in str(results.frames)
        outbound.note_run_image_delivered()
        s.absorb_run_image_delivered(st)
        assert st.image_sent_this_run and not outbound.take_run_image_delivered()
    finally:
        log.close()
    entries = [entry["type"] for entry in json.loads(log._file_path.read_bytes())["entries"]]
    assert entries.count("output_block") == 1 and entries.count("tool_return") == 5
    return [asdict(summary), trace, entries, results.frames, skipped, st.usage_input_tokens, st.usage_output_tokens]


async def exercise(side, worker):
    sys.addaudithook(offline)
    runtime = None
    sys.path.insert(0, str(worker if side == "loader" else Path.cwd()))
    async with AsyncExitStack() as stack:
        if side == "loader":
            from plugin_runtime import PluginRuntime
            from sayu_compat import install
            from service_settings import management_scope
            from plugin_bindings import binding_scope

            data = Path.cwd() / "data"
            install("LocalTools", "", data, source_root=Path.cwd(), runtime_mode="package")
            runtime = PluginRuntime(data)
            runtime.install(Path.cwd(), "LocalTools")
            stack.push_async_callback(runtime.stop)
            stack.enter_context(management_scope(writable=True))
            async with runtime.orm.startup():
                await runtime.orm.migrate()
            stack.enter_context(binding_scope("101", "test", True, writable=True))
        else:
            await stack.enter_async_context(native_database())
        return dict(inputs=await inputs(bool(runtime)), budget=await budget(event(), bool(runtime)),
                    receipts=await receipts(event(), runtime))


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
