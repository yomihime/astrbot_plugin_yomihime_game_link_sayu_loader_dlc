"""Compare local planning, quota and capability APIs with a disposable GsCore database."""

import argparse
import asyncio
from contextlib import asynccontextmanager, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from current_reference import COMMIT, REFERENCE, copy_reference  # noqa: E402
from native_contract import offline  # noqa: E402


def probes(script="scripts/ai_planning_contract.py"):
    return (
        ("ai_core.planning.context", script, "build_task_context has_actionable_task"),
        ("ai_core.planning.pocket_planner", script, "should_plan_first build_plan_hint compose_plan_hint"),
        ("ai_core.wall_clock", script, "install_clock pause_wall_clock excluded_seconds uninstall_clock"),
        ("ai_core.agent_run.state", script, "RunOnceState BUDGET_GATE_PASS"),
        ("ai_core.agent_run.host", script, "RunOnceHost"),
        ("ai_core.agent_run.mixin", script, "RunOnceMixin"),
        ("ai_core.agent_run.support", script, "canonical_tool_call thrash_limit_for"),
        ("ai_core.agent_run.guards", script, (
            "ToolReturnSummary DeliveryGuard DeliveryGuard.track_post_final_request DeliveryGuard.apply_send_message_return "
            "ToolCircuitBreaker ToolCircuitBreaker.record_response_thrash ToolCircuitBreaker.maybe_inject_thrash_fuse "
            "ToolCircuitBreaker.sanitize_and_cap_response ToolCircuitBreaker.inject_post_return_nudges"
        )),
        ("ai_core.capability_agents.profiles", script, "register_builtin_profiles"),
        ("ai_core.capability_agents.evaluator", script, (
            "CapabilityEvaluationResult CapabilityEvaluationResult.to_dict evaluate_capability record_evaluation "
            "get_recent_evaluation list_recent_evaluations_for_owner"
        )),
        ("ai_core.capability_agents.persistence", script, (
            "save_user_profile load_user_profiles delete_user_profile is_user_profile get_profile_as_dto"
        )),
        ("ai_core.budget.config", script, "compute_billable_tokens"),
        ("ai_core.budget.manager", script, (
            "BudgetDecision BudgetManager BudgetManager.evaluate BudgetManager.invalidate BudgetManager.check_scope "
            "BudgetManager.record_usage_scope BudgetManager.flush BudgetManager.reset_scope BudgetManager.usage_total "
            "BudgetManager.ensure_loaded BudgetManager.load_from_db budget_manager"
        )),
        ("ai_core.budget.models", script, (
            "AIBudgetRule.create AIBudgetRule.get_all_rules AIBudgetWhitelist.create AIBudgetWhitelist.get_all_entries "
            "AIBudgetUsageRecord.get_records_since AIBudgetUsageRecord.bulk_add AIBudgetUsageRecord.delete_scope_usage"
        )),
        ("ai_core.planning.runtime", script, "PlanRunContext bind_plan_context reset_plan_context get_plan_context"),
        ("ai_core.planning.models", script, (
            "AIAgentTask.create_task AIAgentTask.get_by_id AIAgentTask.list_for_owner AIAgentTaskLog.add_log "
            "AIAgentArtifact.get_by_id AIAgentArtifact.list_for_root AIAgentArtifact.list_recent_for_root"
        )),
        ("ai_core.planning.kanban", script, (
            "create_kanban_tree get_task_tree get_ready_child_tasks deps_satisfied_for mark_subtask_running "
            "mark_subtask_completed mark_subtask_failed pause_task resume_task pause_task_tree resume_task_tree "
            "refresh_root_status fail_task_tree respawn_child_task"
        )),
        ("ai_core.planning.kanban_tools", script, (
            "KanbanSubtaskSpec evaluate_agent_mesh_capability resume_my_kanban_tree "
            "register_kanban_task artifact_put artifact_get artifact_list artifact_get_recent "
            "extract_res_ids list_my_kanban_tasks pause_my_kanban_tree fail_task_tree"
        )),
        ("ai_core.planning.resolver", script, "resolve_task_ref"),
        ("ai_core.planning.workspace", script, "ensure_workspace task_workspace_root put_artifact"),
        ("ai_core.planning.tool_output_store", script, "format_payload_paginated format_paginated_body load_payload_text"),
        ("ai_core.planning.kanban_executor", script, "select_delivery_artifacts"),
        ("ai_core.control.delegation", script, "await_delegation load_delegation format_delegation"),
        ("ai_core.buildin_tools.control_tools", script, "check_delegation"),
        ("ai_core.cognition.nodes", script, "AICogEdge.link AICogEdge.neighbors link_nodes"),
        ("ai_core.cognition.distill", script, "distill_task_terminal is_worth_distilling"),
    )


@contextmanager
def refused():
    from port_errors import Unsupported

    try:
        yield
    except Unsupported:
        return
    raise AssertionError("private operation unexpectedly succeeded")


@asynccontextmanager
async def native_database():
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

    from gsuid_core.utils.database import base_models as db
    from gsuid_core.ai_core.planning import kanban, outputs_fts, tool_output_store, workspace
    from gsuid_core.ai_core.planning.models import AIAgentTask, AIAgentTaskLog, AIAgentArtifact
    from gsuid_core.ai_core.cognition.nodes import AICogNode, AICogEdge
    from gsuid_core.ai_core.budget.models import AIBudgetRule, AIBudgetUsageRecord, AIBudgetWhitelist

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        # The comparison covers SQLite and cognition writes. Do not schedule
        # FTS updates or a background knowledge index in the reference process.
        with (db.core_db.override_for_test(engine), patch.object(db, "engine", engine),
              patch.object(db, "async_maker", maker), patch.object(kanban, "async_maker", maker),
              patch.object(outputs_fts, "schedule_artifact_upsert"),
              patch.object(tool_output_store, "index_artifact", AsyncMock())):
            async with engine.begin() as conn:
                for model in (AIAgentTask, AIAgentTaskLog, AIAgentArtifact, AICogNode, AICogEdge,
                              AIBudgetRule, AIBudgetUsageRecord, AIBudgetWhitelist):
                    await conn.run_sync(model.__table__.create, checkfirst=True)
            try:
                yield
            finally:
                await workspace.drain_pending_index_tasks()
    finally:
        await engine.dispose()


def profiles():
    from gsuid_core.ai_core import capability_agents as ca, agent_node
    from gsuid_core.ai_core.capability_agents import persistence

    ca.register_builtin_profiles()
    assert agent_node.get_node("memory_curator").source == "builtin"
    assert not ca.delete_user_profile("memory_curator")
    node = agent_node.AgentNode("audit.local", "核查", "按月检查", wall_clock_budget=26, tool_fold_chars=90)
    path = ca.save_user_profile(node)
    assert node.source == "user" and not ca.is_user_profile(node.node_id)
    assert path.is_file() and path.name == "audit.local.json"
    legacy = path.parent / "legacy.json"
    legacy.write_text(json.dumps(dict(profile_id="legacy", system_prompt="先整理")), encoding="utf-8")
    assert ca.load_user_profiles() == 2 and ca.is_user_profile(node.node_id)
    assert agent_node.get_node("legacy").prompt == "先整理"
    dto = persistence.get_profile_as_dto(node.node_id)
    assert dto["wall_clock_budget"] == 26 and dto["tool_fold_chars"] == 90
    assert ca.delete_user_profile("legacy") and not legacy.exists()
    assert ca.delete_user_profile(node.node_id) and not path.exists()
    assert not ca.delete_user_profile(node.node_id)
    return dto


async def run_helpers(sdk):
    from gsuid_core.ai_core import wall_clock as wall
    from gsuid_core.ai_core.agent_run import (
        RunOnceState, RunOnceHost, RunOnceMixin, DeliveryGuard, ToolCircuitBreaker, BUDGET_GATE_PASS,
    )
    from gsuid_core.ai_core.agent_run import support
    from gsuid_core.ai_core.gate import AIDisabledError
    from gsuid_core.ai_core.models import ToolContext

    clock, token = wall.install_clock()
    try:
        with patch.object(wall, "time", SimpleNamespace(time=iter([2., 8.]).__next__)):
            async with wall.pause_wall_clock():
                async with wall.pause_wall_clock():
                    assert clock["depth"] == 2
        assert wall.excluded_seconds(clock) == 6
    finally:
        wall.uninstall_clock(token)
    state = RunOnceState("核对", None, None, None, [], "return", None, None, False, False, False, False, None, False)
    state.context = ToolContext(extra={"image_sent_this_run": True})
    state.pending_async_delivery = True
    state.saw_final_response = True
    DeliveryGuard.track_post_final_request(state)
    DeliveryGuard.apply_send_message_return(state)
    assert state.post_final_requests == 1 and state.image_sent_this_run and not state.pending_async_delivery
    signature = support.canonical_tool_call("stock", {"kind": "summary", "month": 2})
    assert signature == support.canonical_tool_call("stock", '{"month":2,"kind":"summary"}')
    for _ in range(12):
        ToolCircuitBreaker.record_response_thrash(state, [signature])
    assert state.same_tool_streak == 12
    if sdk:
        from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, TextPart
        request = ModelRequest(parts=[])
        ToolCircuitBreaker.maybe_inject_thrash_fuse(state, request, create_by="TEST")
        assert state.thrash_fused and len(request.parts) == 1
        response = ModelResponse(parts=[TextPart("报表"), ToolCallPart("stock", {"kind": "summary", "month": 2})])
        ToolCircuitBreaker.sanitize_and_cap_response(state, response, create_by="TEST")
        assert len(response.parts) == 1 and response.parts[0].content == "报表"
        from gsuid_core.ai_core.agent_run.guards import ToolReturnSummary

        summary = ToolReturnSummary(False, "stock", 4, ("stock", "artifact_put"))
        ToolCircuitBreaker.inject_post_return_nudges(
            state, request, summary, create_by="CapabilityAgent", session_id="test", capability_node_id="audit"
        )
        assert state.fail_fuse_nudged and "stock" in state.context.blocked_tool_names
        assert "artifact_put" not in state.context.blocked_tool_names

    class Local(RunOnceMixin):
        def _resolve_budget_scope(self, event):
            return None

    host = Local()
    assert await host._run_once_budget_gate(state) is BUDGET_GATE_PASS
    try:
        await host._execute_run_once("核对")
    except AIDisabledError as exc:
        assert exc.capability == "agent_run"
    else:
        raise AssertionError("disabled model accepted")
    return [wall.excluded_seconds(clock), state.same_tool_name, state.thrash_fused, RunOnceHost.__name__]


async def budget_checks():
    from gsuid_core.ai_core.budget import budget_manager as manager
    from gsuid_core.ai_core.budget.models import AIBudgetRule, AIBudgetWhitelist, AIBudgetUsageRecord
    from gsuid_core.ai_core.budget.config import budget_config, compute_billable_tokens

    assert budget_config.set_config("enable", True)
    assert await manager.ensure_loaded()
    rid = await AIBudgetRule.create(scope_type="user", scope_id="fixture", limit_day=30)
    manager.invalidate()
    before = await manager.evaluate("", "fixture", "example")
    assert before.allowed and before.enabled and len(before.rule_statuses) == 1
    await manager.record_usage_scope("", "fixture", "example", "test", 25, 10, 5, 3)
    after = await manager.check_scope("", "fixture", "example", "test")
    assert not after.allowed and after.block_rule_id == rid
    assert manager.usage_total(0) == 35 and compute_billable_tokens(25, 10, 5, 3, "total_with_cache") == 43
    await manager.flush()
    rows = await AIBudgetUsageRecord.get_records_since(0)
    assert len(rows) == 1 and rows[0].total_tokens == 35
    await AIBudgetWhitelist.create(user_id="fixture", bot_id="example")
    manager.invalidate()
    exempt = await manager.evaluate("", "fixture", "example")
    assert exempt.allowed and exempt.exempt
    assert await manager.reset_scope("user", "fixture", bot_id="example") == 1
    assert manager.usage_total(0) == 0 and not await AIBudgetUsageRecord.get_records_since(0)
    return [before.enabled, after.block_scope_label, after.block_window.used, exempt.exempt_reason]


async def artifacts(ctx, root, child):
    from gsuid_core.ai_core.planning import kanban_tools as tools, runtime, workspace, models

    plan = runtime.PlanRunContext(task_id=child.id, root_task_id=root.id, agent_profile="audit")
    token = runtime.bind_plan_context(plan)
    try:
        handle = await tools.artifact_put(ctx, title="初稿", body="123456789", artifact_kind="draft")
        draft, = tools.extract_res_ids(handle)
        preview = await tools.artifact_get(ctx, draft, offset=2, limit=3)
        assert "345" in preview and "offset=5" in preview
        body = "出库清单" * 1800
        saved = await tools.artifact_put(ctx, payload=body, summary="出库")
        res_id, = tools.extract_res_ids(saved)
        art = await models.AIAgentArtifact.get_by_id(res_id)
        assert art.payload_path and Path(art.payload_path).read_text(encoding="utf-8") == body
        assert (await tools.artifact_get_recent(ctx)).endswith(body)
        file = workspace.ensure_workspace(root.id, child.id) / "notes.txt"
        file.write_text("二次复核", encoding="utf8")
        ref = await tools.artifact_put(ctx, file_path="notes.txt", summary="结果")
        last, = tools.extract_res_ids(ref)
        assert (await tools.artifact_get(ctx, last)).endswith("二次复核")
        listing = await tools.artifact_list(ctx)
        assert "出库" in listing and "结果" in listing
        assert (await models.AIAgentTask.get_by_id(child.id)).output_artifact_id == last
        return [preview.replace(draft, "<draft>"), saved.replace(res_id, "<report>"), ref.replace(last, "<last>")], art
    finally:
        runtime.reset_plan_context(token)


def context():
    from gsuid_core.models import Event
    from gsuid_core.ai_core.models import ToolContext

    ev = Event(user_type="direct", user_id="fixture", bot_id="example")
    return SimpleNamespace(deps=ToolContext(ev=ev))


async def trees(loader):
    from gsuid_core.ai_core.planning import kanban, kanban_tools as tools, models
    from gsuid_core.ai_core.planning.context import build_task_context, has_actionable_task
    from gsuid_core.ai_core.planning.pocket_planner import build_plan_hint, compose_plan_hint, should_plan_first
    from gsuid_core.ai_core.buildin_tools.control_tools import check_delegation
    from gsuid_core.ai_core.control.delegation import load_delegation
    from gsuid_core.ai_core.cognition.nodes import AICogNode, CogKind, AICogEdge, CogEdgeKind

    ctx = context()
    kw = dict(owner_user_id="fixture", scope_key="user_global:fixture", bot_id="example", persona_name=None,
              session_id=ctx.deps.ev.session_id)
    root, children = await kanban.create_kanban_tree(
        goal="库存复核", subtasks=[dict(description="取数"), dict(description="核对", depends_on=[0])], **kw
    )
    one, two = children
    assert two.dependency_task_ids == [one.id]
    assert kanban.get_ready_child_tasks(children) == [one]
    current = await check_delegation(ctx, "#1")
    assert root.id in current
    pause = await tools.pause_my_kanban_tree(ctx, "#1", "等待报表")
    paused, rows = await kanban.get_task_tree(root.id)
    assert paused.status == "paused" and all(item.status == "paused" for item in rows)
    assert await has_actionable_task("fixture")
    assert not await has_actionable_task("fixture", current_group_id="elsewhere")
    assert not await build_task_context("fixture", current_group_id="elsewhere")
    text = await build_task_context("fixture")
    assert root.goal in text and f"dlg_{root.id}" in text
    assert should_plan_first(root.goal, recent_eval=True) and not should_plan_first(root.goal)
    hint = await compose_plan_hint(root.goal, "fixture")
    assert hint == build_plan_hint(root.goal)
    assert not kanban.get_ready_child_tasks(rows, root_status=paused.status)
    if loader:
        with refused():
            await tools.resume_my_kanban_tree(ctx, "#1")
        assert (await models.AIAgentTask.get_by_id(root.id)).status == "paused"
    assert (await kanban.resume_task_tree(root.id)).ok
    assert await kanban.mark_subtask_running(one) and not await kanban.mark_subtask_running(one)
    values, art = await artifacts(ctx, root, one)
    await kanban.mark_subtask_completed(one, art.id)
    refreshed, rows = await kanban.get_task_tree(root.id)
    assert [t.id for t in kanban.get_ready_child_tasks(rows)] == [two.id]
    assert await kanban.pause_task(two.id) and await kanban.resume_task(two.id)
    assert await kanban.mark_subtask_running(two)
    await kanban.mark_subtask_completed(two)
    done = await load_delegation(root.id)
    assert done.status == "done" and art.id in done.artifacts
    episode = await AICogNode.get(CogKind.EPISODE, "task:" + root.id)
    artifact = await AICogNode.get(CogKind.ARTIFACT, art.id)
    assert episode and artifact
    assert (artifact.id, CogEdgeKind.DERIVED_FROM.value) in await AICogEdge.neighbors(episode.id)
    assert not (await kanban.pause_task_tree(root.id)).ok
    assert "completed_untracked" in await check_delegation(ctx, root.id)
    completed = await tools.list_my_kanban_tasks(ctx, status="completed")
    assert root.id in completed
    failed, steps = await kanban.create_kanban_tree(goal="后续复查", subtasks=[dict(description="拉表")], **kw)
    await kanban.mark_subtask_failed(steps[0], "缺少输入")
    broken = await models.AIAgentTask.get_by_id(steps[0].id)
    assert (await kanban.respawn_child_task(broken, new_description="再核对"))[0]
    assert (await models.AIAgentTask.get_by_id(broken.id)).respawn_count == 1
    report = await tools.fail_task_tree(ctx, "后续复查", "取消")
    assert (await models.AIAgentTask.get_by_id(broken.id)).status == "failed"
    assert not (await tools.register_kanban_task(ctx, "空", [])).startswith("✅")
    spec = tools.KanbanSubtaskSpec(description="核对报表", agent_profile="memory_curator")
    rejection = await tools.register_kanban_task(ctx, "报表", [spec])
    assert "请先调用" in rejection
    result = json.loads(await tools.evaluate_agent_mesh_capability(ctx, "报表"))
    assert not result["covered"] and "AIDisabledError" in str(result["risk_notes"])
    after = await tools.register_kanban_task(ctx, "报表", [spec])
    assert "covered=false" in after
    denied = await tools.resume_my_kanban_tree(ctx, "#1")
    assert "恢复失败" in denied
    return dict(current=current.replace(root.id, "<root>"), pause=pause, completed=completed.replace(root.id, "<root>"),
                hint=hint, paused_context=text.replace(paused.updated_at.strftime("%m-%d %H:%M"), "<time>")
                                              .replace(root.id, "<root>"),
                failed=report.replace(failed.id, "<failed>"), artifacts=values, denied=denied,
                evaluator=[rejection, result["risk_notes"], after]), root, art


async def boundaries(runtime, root, art):
    from plugin_bindings import binding_scope
    from gsuid_core.ai_core import capability_agents as ca
    from gsuid_core.ai_core.agent_node import AgentNode
    from gsuid_core.ai_core.budget import budget_manager
    from gsuid_core.ai_core.planning import kanban, models, workspace, kanban_tools as tools
    from gsuid_core.ai_core.planning.tool_output_store import load_payload_text

    with refused():
        ca.save_user_profile(AgentNode("bad", "越权", "数据"))
    with refused():
        await kanban.get_task_tree(root.id)
    with binding_scope("other", "example", True, writable=True):
        assert await models.AIAgentTask.get_by_id(root.id) is None
        assert await models.AIAgentArtifact.get_by_id(art.id) is None
        assert not budget_manager.is_loaded
        with refused():
            await tools.artifact_get(context(), art.id)
        with refused():
            await budget_manager.evaluate("", "fixture", "example")
        with refused():
            load_payload_text(payload_inline="", payload_path=art.payload_path)
    with binding_scope("fixture", "example", True, writable=False):
        assert (await models.AIAgentTask.get_by_id(root.id)).status == "completed"
        with refused():
            await kanban.fail_task_tree(root.id, "越权")
        with refused():
            await workspace.put_artifact("越权")
        with refused():
            await budget_manager.reset_scope("global")
    with binding_scope("fixture", "example", True, writable=True):
        for path in ("../escape", "/outside", "C:/other", "x:stream"):
            with refused():
                workspace.ensure_workspace(root.id, path)
        with refused():
            await tools.artifact_put(context(), file_path="../outside.txt")
        with refused():
            await kanban.create_kanban_tree(goal="禁止后台", owner_user_id="fixture", scope_key="user_global:fixture",
                                            bot_id="example", persona_name=None, recurring_trigger="daily")
        assert len(await models.AIAgentTask.list_for_owner("fixture")) == 2
    await runtime.stop()
    with refused():
        ca.load_user_profiles()
    with refused():
        budget_manager.usage_total(0)
    with refused():
        await models.AIAgentTask.get_by_id(root.id)


async def observe(kind, archive, sdk):
    sys.addaudithook(offline)
    sys.path.insert(0, str(archive if kind == "loader" else Path.cwd()))
    if kind == "native":
        async with native_database():
            profile = profiles()
            run = await run_helpers(sdk)
            budget = await budget_checks()
            planning, _, _ = await trees(False)
    else:
        from plugin_runtime import PluginRuntime
        from sayu_compat import install
        from service_settings import management_scope
        from plugin_bindings import binding_scope

        data = Path.cwd() / "data"
        install("fixture", "", data)
        runtime = PluginRuntime(data)
        runtime.install(Path.cwd(), "fixture")
        try:
            with management_scope(writable=True):
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
                profile = profiles()
                with refused():
                    from gsuid_core.ai_core.agent_node import AgentNode
                    from gsuid_core.ai_core.capability_agents import save_user_profile
                    save_user_profile(AgentNode("../escape", "越界", "数据"))
                run = await run_helpers(sdk)
                with binding_scope("fixture", "example", True, writable=True):
                    budget = await budget_checks()
                    planning, root, art = await trees(True)
            await boundaries(runtime, root, art)
        finally:
            await runtime.stop()
    return dict(profile=profile, run=run, budget=budget, planning=planning)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--child", choices=("native", "loader"))
    parser.add_argument("--sdk-tools", action="store_true")
    args = parser.parse_args()
    archive = args.archive.resolve()
    digest = sha256(archive.read_bytes()).hexdigest()
    if digest != args.archive_sha256:
        parser.error("archive hash mismatch")
    if args.child:
        report = asyncio.run(observe(args.child, archive, args.sdk_tools))
    else:
        report = {"reference": COMMIT, "worker_sha256": digest}
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            copy_reference(args.reference.resolve(), root / "native")
            (root / "loader").mkdir()
            for kind, exe in (("native", sys.executable), ("loader", args.loader_python.resolve())):
                output = root / (kind + ".json")
                subprocess.run(
                    [str(exe), "-IB", "-X", "utf8", __file__, "--child", kind, "--archive", str(archive),
                     "--archive-sha256", digest, "--output", str(output), *(["--sdk-tools"] if args.sdk_tools else [])],
                    cwd=root / kind, check=True, timeout=120,
                )
                report[kind] = json.loads(output.read_bytes())
        for section, value in report["native"].items():
            assert value == report["loader"][section], section
    args.output.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True), encoding="utf-8")


if __name__ == "__main__":
    main()
