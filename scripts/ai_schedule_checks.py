"""Use the actual public tools, database and APScheduler on both sides."""

from copy import copy
import re


def context(event):
    from pydantic_ai import RunContext
    from pydantic_ai.usage import RunUsage
    from gsuid_core.ai_core.models import ToolContext

    return RunContext(
        deps=ToolContext(ev=event, parent_session_id=event.session_id),
        model=None, usage=RunUsage(),
    )


async def approvals(event):
    from gsuid_core.ai_core import buildin_tools as tools
    from gsuid_core.ai_core.approval import AIApprovalRequest as table

    ctx = context(event)
    first = await tools.request_user_approval(ctx, "borrow a book")
    row = await table.get_pending_by_dedupe("agent:borrow a book")
    assert row and row.short_id in first and row.status == "pending"
    results = [
        first,
        await tools.request_user_approval(ctx, "borrow a book"),
        await tools.check_approval(ctx, "#" + row.short_id),
        await tools.list_pending_approvals(ctx),
        await tools.check_approval(ctx, "absent"),
    ]
    assert all(row.short_id in r for r in results[:4])
    assert "borrow a book" in results[2] and "borrow a book" in results[3]
    return [re.sub(r"剩余 \d+ 秒", "剩余 N 秒", r.replace(row.short_id, "<id>")) for r in results]


async def schedules(event):
    from gsuid_core.ai_core import buildin_tools as tools
    from gsuid_core.ai_core import scheduled_task as api
    from gsuid_core.ai_core.gate import AIDisabledError
    from gsuid_core.ai_core.tool_health import user_has_active_schedules
    from gsuid_core.aps import scheduler

    ctx = context(event)
    model = api.AIScheduledTask
    assert not await user_has_active_schedules(event.user_id)
    assert await api.startup.init_scheduled_tasks() is None
    results = [
        await tools.list_scheduled_tasks(ctx),
        await tools.schedule_task(ctx, "once", "missing"),
        await tools.schedule_task(ctx, "interval", "invalid", interval_value=-1),
        await tools.query_scheduled_task(ctx, "absent"),
    ]
    at = "2037-05-08 09:00:00"
    added = await tools.schedule_task(ctx, "once", "first", run_time=at)
    periodic = await tools.schedule_task(
        ctx, "interval", "second", start_time=at, interval_value=10, interval_type="minutes",
    )
    task_ids = re.findall(r"scheduled_task_[a-f0-9]{12}", added + periodic)
    assert len(task_ids) == 2, (added, periodic)
    once, recurring = task_ids
    assert await user_has_active_schedules(event.user_id)
    assert all(scheduler.get_job(key).args == (key,) for key in task_ids)
    results.extend([
        added, periodic,
        await tools.modify_scheduled_task(ctx, once, task_prompt="edited", run_time="2037-05-08 11:00:00"),
        await tools.query_scheduled_task(ctx, once),
        await tools.list_scheduled_tasks(ctx),
        await tools.pause_scheduled_task(ctx, once),
        await tools.pause_scheduled_task(ctx, recurring),
    ])
    assert "edited" in results[-4] and "second" in results[-3]
    assert scheduler.get_job(recurring).next_run_time is None
    assert (await model.get_by_task_id(recurring)).status == "paused"
    results.append(await tools.resume_scheduled_task(ctx, recurring))
    assert scheduler.get_job(recurring).next_run_time is not None
    assert await api.reload_pending_tasks() == 2
    await api.execute_scheduled_task(once)
    row = await model.get_by_task_id(once)
    assert row.user_id == event.user_id and row.status == "pending" and row.task_prompt == "edited"
    results.append(await tools.cancel_scheduled_task(ctx, recurring))
    assert scheduler.get_job(recurring) is None
    assert await api.executor.cleanup_completed_tasks() == 0
    assert await user_has_active_schedules(event.user_id)
    for tool, query in ((tools.web_fetch_tool, "https://example.invalid/"), (tools.web_search_tool, "books")):
        try:
            await tool(ctx, query)
        except AIDisabledError as exc:
            results.append(f"{type(exc).__name__}: {exc}")
        else:
            raise AssertionError("web tool ignored the disabled AI switch")

    return [
        re.sub(r"创建时间: \d{4}-\d\d-\d\d \d\d:\d\d:\d\d", "创建时间: <time>",
               text.replace(once, "<once>").replace(recurring, "<interval>"))
        for text in results
    ]


async def check_guards(event, denied):
    from gsuid_core.ai_core import buildin_tools as tools
    from gsuid_core.ai_core import scheduled_task as api
    from gsuid_core.ai_core.tool_health import user_has_active_schedules
    from gsuid_core.aps import scheduler
    from port_errors import Unsupported

    model = api.AIScheduledTask
    row, = await model.select_rows(status="pending")
    await denied(user_has_active_schedules("another"))
    other = copy(event)
    other.user_id = "another"
    ctx = context(event)
    ctx.deps.events_by_seq[7] = other
    await denied(tools.schedule_task(ctx, "once", "foreign", run_time="2037-05-08 11:00:00", source_seq=7))
    assert len(await model.select_rows(status="pending")) == 1
    protected = scheduler.add_job(lambda: None, "interval", minutes=60, id="owned-by-plugin")
    for changes in ({"user_id": "another"}, {"bot_id": "another"}, {"task_id": protected.id}):
        try:
            api.executor.register_restored_task(row.model_copy(update=changes), 0)
        except Unsupported:
            pass
        else:
            raise AssertionError("restored a foreign job")
    assert scheduler.get_job(protected.id) is protected
    return row.task_id
