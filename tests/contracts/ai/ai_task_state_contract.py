"""Task and turn processing against the same offline planning board and budget tables."""

import json
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path

from contracts.ai.ai_planning_contract import native_database
from contracts.ai.ai_proactive_contract import event
from contracts.ai.fixtures import installed, managed_database, select_side
from contracts.support.worker_cases import denied, denied_call, refused


def probes(script="tests/contracts/ai/ai_task_state_contract.py"):
    return (
        ("ai_core.planning.recurring", script, "parse_trigger_spec"),
        ("ai_core.planning.kanban", script, (
            "list_root_tasks approve_subtask abort_task recover_zombie_subtasks compute_kanban_column "
            "list_armed_templates list_armed_subtask_templates clone_tree_for_fire clone_subtask_for_fire "
            "disarm_template disarm_subtask_template get_pending_recurring_templates_ready_to_arm "
            "has_active_recurring_subtask is_recurring_subtask_template is_leaf_root"
        )),
        ("ai_core.planning.models", script, (
            "classify_task_node_role AIAgentTask.load_board_nodes AIAgentTask.child_status_counts "
            "AIAgentTask.get_root_by_ordinal AIAgentTask.list_by_status AIAgentTask.list_recurring_triggers_for_roots "
            "AIAgentTaskLog.get_for_task AIAgentTaskLog.count_by_event"
        )),
    )


def turn_probes(script="tests/contracts/ai/ai_task_state_contract.py::ai_turns"):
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


OWNER = dict(owner_user_id="101", scope_key="user_global:101", bot_id="test", persona_name=None)


def triggers():
    from gsuid_core.ai_core.planning.recurring import parse_trigger_spec

    parsed = [parse_trigger_spec(s) for s in (
        "interval: 60", "cron: 0 9 * *", "cron: 0 9 * * 1-5", "cron: 0 0 * * 5-1,7",
        "cron: 15 22 * * mon-fri", "cron: 15 22 * * 2/2",
    )]
    assert parsed[2][1]["day_of_week"] == "0,1,2,3,4"
    errors = []
    for spec in ("daily", "interval:59", "cron: *", "cron: * * * * 8", "cron: * * * * */0", "cron: * * * * xyz"):
        try:
            parse_trigger_spec(spec)
        except ValueError as exc:
            errors.append(str(exc))
        else:
            raise AssertionError(spec)
    return parsed, errors


async def decisions(loader):
    from gsuid_core.ai_core.planning import kanban as k
    from gsuid_core.ai_core.planning.models import AIAgentTask as Task
    from gsuid_core.ai_core.planning.models import AIAgentTaskLog as Log

    root, children = await k.create_kanban_tree(
        **OWNER, goal="核对", subtasks=[dict(description="复核"), dict(description="签收")]
    )
    if loader:
        await denied(lambda: k.request_subtask_approval(children[0], "需要回执"))
        assert (await Task.get_by_id(children[0].id)).status == "pending"
        assert not await Log.count_by_event(children[0].id, "approval")
    results = []
    for child, approve in zip(children, (True, False)):
        await Task.update_data_by_data({"id": child.id}, {"status": "waiting_approval", "failure_reason": "核对"})
        waiting = await Task.get_by_id(child.id)
        assert await k.refresh_root_status(root.id) == "waiting_approval"
        assert k.compute_kanban_column(waiting) == "Blocked"
        if loader:
            from service_settings import management_scope

            with management_scope(), refused():
                await k.approve_subtask(waiting, approve)
        result = await k.approve_subtask(waiting, approve, "已查看")
        assert result[0]
        current = await Task.get_by_id(child.id)
        assert current.status == ("pending" if approve else "failed")
        if loader:
            with refused():
                await k.approve_subtask(waiting, not approve)
        assert await Log.count_by_event(child.id, "approval") == 1
        results.append((result, current.failure_reason, (await Log.get_for_task(child.id))[-1].content,
                        await k.approve_subtask(current, False)))
    roots, board = await Task.load_board_nodes(owner_user_id="101", status="running")
    assert [r.id for r in roots] == [root.id] and len(board[root.id]) == 2
    assert (await Task.get_root_by_ordinal(root.ordinal, owner_user_id="101")).id == root.id
    roots = await k.list_root_tasks(owner_user_id="101", bot_id="test", scope_key="user_global:101")
    assert [r.id for r in roots] == [root.id]
    await k.abort_task(children[0].id, "取消")
    counts = (await Task.child_status_counts([root.id]))[root.id]
    assert counts == {"cancelled": 1, "failed": 1}
    return results, counts


async def recovery(loader):
    from gsuid_core.ai_core.planning import kanban as k
    from gsuid_core.ai_core.planning.models import AIAgentTask as Task
    from gsuid_core.ai_core.planning.models import AIAgentTaskLog as Log

    root, (stale, live) = await k.create_kanban_tree(
        **OWNER, goal="汇总", subtasks=[dict(description="重试"), dict(description="进行中")]
    )
    leaf, _ = await k.create_kanban_tree(**OWNER, goal="独立", root_agent_profile="audit")
    assert k.is_leaf_root(leaf, 0)
    for node in (root, stale, live, leaf):
        assert await k.mark_subtask_running(node)
    await Task.update_data_by_data({"id": stale.id}, {"last_heartbeat_at": datetime.now() - timedelta(hours=1)})
    await Task.update_data_by_data({"id": leaf.id}, {"last_heartbeat_at": None})
    if loader:
        from plugin_bindings import binding_scope

        with binding_scope("101", "test", True), refused():
            await k.recover_zombie_subtasks()
        with binding_scope("102", "test", True, writable=True):
            assert not await k.list_root_tasks() and await k.recover_zombie_subtasks() == 0
            await denied(lambda: k.list_root_tasks(owner_user_id="101"))
    assert await k.recover_zombie_subtasks() == 2
    assert await k.recover_zombie_subtasks() == 0
    running = {item.id for item in await Task.list_by_status("running")}
    assert {live.id, root.id} <= running and not {leaf.id, stale.id} & running
    return [(await Log.get_for_task(node.id))[-1].content for node in (leaf, stale)]


async def paused_templates(loader):
    from gsuid_core.ai_core.planning import kanban as k
    from gsuid_core.ai_core.planning.models import AIAgentTask as Task

    root, (normal,) = await k.create_kanban_tree(**OWNER, goal="暂停", subtasks=[dict(description="普通")])
    periodic = Task(**OWNER, goal="周期", node_kind="subtask", parent_task_id=root.id, root_task_id=root.id,
                    recurring_trigger="interval:60", recurring_status="armed")
    await Task.batch_insert_data([periodic])
    assert (await k.pause_task_tree(root.id)).ok
    if loader:
        await denied(lambda: k.resume_task_tree(root.id))
        paused, children = await k.get_task_tree(root.id)
        assert paused.status == "paused" and all(t.status == "paused" for t in children)
        assert (await Task.get_by_id(periodic.id)).recurring_status == "paused"
    await Task.update_data_by_data({"id": periodic.id}, {"recurring_until": datetime.now() - timedelta(days=1)})
    result = await k.resume_task_tree(root.id)
    assert result.ok and (await Task.get_by_id(normal.id)).status == "pending"
    assert (await Task.get_by_id(periodic.id)).recurring_status == "disarmed"
    return result.detail


async def templates(loader):
    from gsuid_core.ai_core.planning import kanban as k
    from gsuid_core.ai_core.planning import recurring
    from gsuid_core.ai_core.planning.models import AIAgentTask as Task
    from gsuid_core.ai_core.planning.models import classify_task_node_role

    # Import existing rows only. No scheduler is started in either process.
    root = Task(**OWNER, goal="模板", recurring_trigger="interval:120", recurring_status="armed")
    root.root_task_id = root.id
    child = dict(**OWNER, node_kind="subtask", parent_task_id=root.id, root_task_id=root.id)
    first = Task(**child, goal="检查", agent_profile="audit", params_override={"month": 3})
    last = Task(**child, goal="整理", dependency_task_ids=[first.id])
    repeat = Task(**child, goal="追踪", recurring_trigger="interval:60", recurring_status="armed")
    if loader:
        from plugin_bindings import binding_scope
        from service_settings import management_scope

        with management_scope(), refused():
            await Task.batch_insert_data([root])
        denied_call(lambda: recurring.schedule_template(root.id, root.recurring_trigger))
        await denied(lambda: k.arm_template(root, root.recurring_trigger))
        await denied(lambda: k.arm_recurring_subtask(repeat, repeat.recurring_trigger))
    await Task.batch_insert_data([root, first, last, repeat])
    template, = await k.list_armed_templates()
    periodic, = await k.list_armed_subtask_templates()
    assert template.id == root.id and periodic.id == repeat.id
    assert k.is_recurring_subtask_template(periodic) and k.has_active_recurring_subtask([periodic])
    unarmed = Task(**child, goal="待定", recurring_trigger="interval:120")
    assert k.get_pending_recurring_templates_ready_to_arm([periodic, unarmed]) == [unarmed]
    triggers = (await Task.list_recurring_triggers_for_roots([root.id]))[root.id]
    if loader:
        with binding_scope("102", "test", True, writable=True):
            assert not await k.list_armed_templates()
            await denied(lambda: k.clone_tree_for_fire(template))
            await denied(lambda: k.clone_subtask_for_fire(periodic))
            assert not await k.list_root_tasks()
        with binding_scope("101", "test", True):
            assert (await k.list_armed_templates())[0].id == root.id
            await denied(lambda: k.clone_tree_for_fire(template))
            await denied(lambda: k.disarm_template(root.id))
    copy, nodes = await k.clone_tree_for_fire(template)
    assert copy.template_root_id == root.id and copy.id != root.id and copy.trigger_ref == root.id
    assert nodes[1].dependency_task_ids == [nodes[0].id] and nodes[0].id != first.id
    assert nodes[0].params_override == first.params_override and not nodes[2].recurring_trigger
    item = await k.clone_subtask_for_fire(periodic)
    assert item.template_subtask_id == repeat.id and item.root_task_id == root.id and not item.dependency_task_ids
    assert [r.id for r in await k.list_root_tasks(trigger_source="recurring")] == [copy.id]
    assert await k.disarm_subtask_template(repeat.id) and await k.disarm_template(root.id)
    assert not await k.list_armed_templates() and not await k.list_armed_subtask_templates()
    assert await k.clone_subtask_for_fire(periodic) is None
    counts = [(await Task.get_by_id(t.id)).fire_count for t in (root, repeat)]
    assert counts == [1, 1]
    return triggers, counts, [classify_task_node_role(t) for t in (root, periodic, copy, item)], copy.status, item.status


@asynccontextmanager
async def task_board(side, worker):
    if select_side(side, worker):
        async with native_database():
            yield None
        return
    from plugin_bindings import binding_scope

    async with installed("LocalTools", source=Path.cwd(), package=True) as runtime:
        async with managed_database(runtime):
            with binding_scope("101", "test", True, writable=True):
                yield runtime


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
        for field in ("group_id", "user_id", "bot_id"):
            foreign = event()
            setattr(foreign, field, "other")
            with refused():
                await p.check_budget_gate(None, foreign)
    return [result.block_scope_label, result.block_window.used]


async def inputs(loader):
    from gsuid_core.ai_core import turn_pipeline as p
    from gsuid_core.ai_core.agent_run import support as s
    from pydantic_ai.messages import (
        ImageUrl,
        ModelRequest,
        ModelResponse,
        ToolCallPart,
        ToolReturnPart,
        UserPromptPart,
    )

    ev, messages = event(), ["question"]
    now = datetime(2024, 2, 29, 10, 20, 30)
    p.stamp_current_time(messages, now)
    assert messages[0].endswith(p.current_time_line(now))
    await p.apply_summary_guard(ev, messages)
    value = p.apply_absolute_length_guard(ev, "甲" * 60001)
    assert value == ev.raw_text and len(value) > 60000
    if loader:
        await denied(lambda: p.apply_summary_guard(ev, messages))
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
    from contracts.ai.ai_media_contract import ReplySink, command
    from gsuid_core.ai_core import outbound
    from gsuid_core.ai_core import turn_pipeline as p
    from gsuid_core.ai_core.agent_run import (
        DeliveryGuard,
        RunOnceState,
        ToolCircuitBreaker,
    )
    from gsuid_core.ai_core.agent_run import support as s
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
            with refused():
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
                await denied(lambda: send("private", "another"))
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


async def exercise_task_state(side, worker):
    async with task_board(side, worker) as runtime:
        loader = runtime is not None
        return dict(triggers=triggers(), decisions=await decisions(loader),
                    recovery=await recovery(loader), templates=await templates(loader),
                    paused=await paused_templates(loader))


async def exercise_turns(side, worker):
    async with task_board(side, worker) as runtime:
        loader = runtime is not None
        return dict(inputs=await inputs(loader), budget=await budget(event(), loader),
                    receipts=await receipts(event(), runtime))
