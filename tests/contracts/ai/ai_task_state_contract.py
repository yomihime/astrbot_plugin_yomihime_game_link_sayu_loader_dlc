"""Compare manual task transitions and stored templates in isolated databases."""

from contextlib import AsyncExitStack
from datetime import datetime, timedelta
from pathlib import Path
import sys

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.ai.ai_planning_contract import native_database, refused  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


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
    from gsuid_core.ai_core.planning.models import AIAgentTask as Task, AIAgentTaskLog as Log

    root, children = await k.create_kanban_tree(
        **OWNER, goal="核对", subtasks=[dict(description="复核"), dict(description="签收")]
    )
    if loader:
        with refused():
            await k.request_subtask_approval(children[0], "需要回执")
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
    from gsuid_core.ai_core.planning.models import AIAgentTask as Task, AIAgentTaskLog as Log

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
            with refused():
                await k.list_root_tasks(owner_user_id="101")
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
        with refused():
            await k.resume_task_tree(root.id)
        paused, children = await k.get_task_tree(root.id)
        assert paused.status == "paused" and all(t.status == "paused" for t in children)
        assert (await Task.get_by_id(periodic.id)).recurring_status == "paused"
    await Task.update_data_by_data({"id": periodic.id}, {"recurring_until": datetime.now() - timedelta(days=1)})
    result = await k.resume_task_tree(root.id)
    assert result.ok and (await Task.get_by_id(normal.id)).status == "pending"
    assert (await Task.get_by_id(periodic.id)).recurring_status == "disarmed"
    return result.detail


async def templates(loader):
    from gsuid_core.ai_core.planning import kanban as k, recurring
    from gsuid_core.ai_core.planning.models import AIAgentTask as Task, classify_task_node_role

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
        with refused():
            recurring.schedule_template(root.id, root.recurring_trigger)
        with refused():
            await k.arm_template(root, root.recurring_trigger)
        with refused():
            await k.arm_recurring_subtask(repeat, repeat.recurring_trigger)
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
            with refused():
                await k.clone_tree_for_fire(template)
            with refused():
                await k.clone_subtask_for_fire(periodic)
            assert not await k.list_root_tasks()
        with binding_scope("101", "test", True):
            assert (await k.list_armed_templates())[0].id == root.id
            with refused():
                await k.clone_tree_for_fire(template)
            with refused():
                await k.disarm_template(root.id)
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


async def exercise(side, worker):
    sys.addaudithook(offline)
    loader = side == "loader"
    sys.path.insert(0, str(worker if loader else Path.cwd()))
    async with AsyncExitStack() as stack:
        if loader:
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
        return dict(triggers=triggers(), decisions=await decisions(loader),
                    recovery=await recovery(loader), templates=await templates(loader),
                    paused=await paused_templates(loader))


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
