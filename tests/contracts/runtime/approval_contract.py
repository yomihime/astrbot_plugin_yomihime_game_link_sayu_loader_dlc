"""Run identical plugin approvals with a private database and no transport or model."""

import argparse
import asyncio
import json
import re
import subprocess
import sys
from contextlib import chdir, nullcontext
from copy import copy
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.reference import REFERENCE, copy_reference  # noqa: E402


def context(event):
    from gsuid_core.ai_core.models import ToolContext
    from pydantic_ai import RunContext
    from pydantic_ai.usage import RunUsage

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


def identity():
    from gsuid_core.models import Event

    return Event(
        user_id="reader", bot_id="adapter", WS_BOT_ID="adapter", bot_self_id="receiver",
        user_type="direct", group_id=None, user_pm=6, raw_text="words",
    )


async def scenario(register):
    from gsuid_core.ai_core import approval as api
    from gsuid_core.ai_core.approval import models

    calls = []

    async def resolve(row, accepted, note):
        calls.append([row.title, row.category, row.operator_user_id, row.status, accepted, note])
        return "observed"

    with register:
        api.register_approval_category("reading", resolve)
        api.register_builtin_categories()

    event = identity()
    actor = event.user_id
    table = api.AIApprovalRequest
    assert not api.is_master(actor) and not api.is_full_access(actor)
    assert not await api.match_confirm_message(event)
    assert not await table.list_recent()
    question = await api.submit("reading", "status", event, "user", "question")
    assert api.has_pending(actor)
    assert (await api.locate(actor, "#" + question.short_id))[0].request_id == question.request_id
    assert await api.resolve(question.request_id, True, actor, "yes") == "observed"
    assert await table.claim_status(question.id, "rejected") is False
    assert not api.has_pending(actor)
    await api.log_question(event, "ask", "reply", True)
    await api.log_question(event, "late", "", False)
    request = await api.submit("reading", "first", event, "user", dedupe_key="now")
    assert request.confirm_code_hash and request.expires_at > request.created_at
    assert api.submit_meta(request.request_id) == (False, False)
    same = await api.submit("reading", "second", event, "user", dedupe_key="now")
    assert same.request_id == request.request_id and api.submit_meta(request.request_id) == (False, True)
    assert len(await api.list_pending_for_resolver(actor)) == 1
    assert models.session_has_pending(event.session_id)
    assert await api.resolve(request.short_id, False, actor, "no") == "observed"
    assert not models.session_has_pending(event.session_id)
    api.set_full_access(actor, True)
    assert api.is_full_access(actor, event)
    approved = await api.submit("reading", "exempt", event, "user", allow_full_access_exempt=True)
    assert approved.status == "auto_approved" and not approved.confirm_code_hash
    elevated = await api.submit("reading", "elevated", event, "master", allow_full_access_exempt=True)
    assert elevated.status == "pending"
    assert "PM=0" in await api.resolve(elevated.request_id, True, actor)
    api.set_full_access(actor, False)
    assert not api.is_full_access(actor)
    await table.add(
        request_id="expired", short_id="expired", operator_user_id=actor, bot_id=event.bot_id,
        category="reading", created_at=1, expires_at=0, title="deadline", audience="user",
    )
    assert await api.expire_due() == 1 and await api.expire_due() == 0
    api.grant_tool_call(actor, "tool", "x")
    assert not api.consume_tool_grant(actor, "tool", "y")
    assert api.consume_tool_grant(actor, "tool", "x") and not api.consume_tool_grant(actor, "tool", "x")
    assert len(calls) == 2
    tools = await approvals(event)
    rows = sorted([
        [r.title, r.interaction, r.status, r.bot_id, r.operator_user_id, r.operator_user_pm,
         r.resolved_note, r.resolved_via, bool(r.confirm_code_hash)]
        for r in await table.list_recent()
    ])
    return [calls, rows, api.has_pending(actor), tools, await schedules(event)]


async def native():
    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    from gsuid_core.utils.database import base_models

    await base_models.init_database()
    try:
        from gsuid_core.ai_core import approval, scheduled_task
        from gsuid_core.aps import shutdown_scheduler, start_scheduler
        from gsuid_core.utils.database import startup

        await startup.create_core_tables()
        assert approval.AIApprovalRequest is not None and scheduled_task.AIScheduledTask is not None
        await start_scheduler()
        try:
            return await scenario(nullcontext())
        finally:
            await shutdown_scheduler()
    finally:
        await base_models.engine.dispose()


async def denied(action):
    from port_errors import Unsupported

    try:
        await action
    except Unsupported:
        return
    raise AssertionError("approval crossed an authority boundary")


async def loader(worker, root):
    sys.addaudithook(offline)
    sys.path.insert(0, str(worker))
    import sayu_compat
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from service_settings import management_scope

    data = root / "data"

    async def open_runtime():
        sayu_compat.install("Reader", "reader", data, source_root=root, runtime_mode="package")
        runtime = PluginRuntime(data)
        runtime.install(root, "Reader")
        with management_scope(writable=True):
            from gsuid_core.ai_core import scheduled_task

            assert scheduled_task.AIScheduledTask is not None
            async with runtime.orm.startup():
                await runtime.orm.migrate()
        await runtime.aps.start_scheduler()
        return runtime

    runtime = await open_runtime()
    try:
        from gsuid_core.ai_core import approval as api

        model = api.AIApprovalRequest
        with binding_scope("reader", "adapter", True, writable=True):
            result = await scenario(management_scope(writable=True))
            task_id = await check_guards(identity(), denied)
            row, = [r for r in await model.list_pending() if r.title == "elevated"]
            await denied(api.resolve(row.request_id, True, api.CONSOLE_RESOLVER))
            await denied(api.resolve(row.request_id, True, "other"))
            await denied(asyncio.create_task(model.list_recent()))
            changed = row.model_copy(update={"audience": "user", "confirm_code_hash": ""})
            await denied(api.resolve_row(changed, True, "reader"))
            assert (await model.get_by_request_id(row.request_id)).status == "pending"
        for actor, adapter in (("other", "adapter"), ("reader", "other")):
            with binding_scope(actor, adapter, True, writable=True):
                from gsuid_core.ai_core import scheduled_task

                assert not await scheduled_task.AIScheduledTask.select_rows()
                assert await scheduled_task.reload_pending_tasks() == 0
                assert not await model.list_recent() and not api.has_pending(actor)
                await denied(api.submit("reading", "other", identity(), "user"))
        with binding_scope("reader", "adapter", True):
            await denied(api.log_question(identity(), "ask", "reply", True))
    finally:
        await runtime.stop()
    runtime = await open_runtime()
    try:
        from gsuid_core.ai_core import scheduled_task as reopened
        from gsuid_core.ai_core.approval import (
            AIApprovalRequest,
            has_pending,
            prime_pending,
        )

        with binding_scope("reader", "adapter", True, writable=True):
            await denied(model.list_recent())
            await prime_pending()
            assert has_pending("reader") and len(await AIApprovalRequest.list_recent()) == len(result[1])
            await denied(scheduled_task.reload_pending_tasks())
            assert runtime.scheduler.get_job(task_id) is None
            assert await reopened.reload_pending_tasks() == 1
            assert runtime.scheduler.get_job(task_id).func is reopened.execute_scheduled_task
    finally:
        await runtime.stop()
    return result


def main():
    if sys.argv[1:] == ["--native-child"]:
        Path("contract.json").write_text(json.dumps(asyncio.run(native())), encoding="utf-8")
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", required=True, type=Path)
    parser.add_argument("--worker-sha256", required=True)
    args = parser.parse_args()
    archive = args.worker.resolve()
    if sha256(archive.read_bytes()).hexdigest() != args.worker_sha256:
        parser.error("unexpected worker archive")
    with TemporaryDirectory() as temp:
        folder = Path(temp)
        copy_reference(REFERENCE, folder)
        subprocess.run(
            [sys.executable, "-IB", "-X", "utf8", Path(__file__).resolve(), "--native-child"],
            cwd=folder, check=True, timeout=90,
        )
        expected = json.loads((folder / "contract.json").read_bytes())
    with TemporaryDirectory() as temp, chdir(temp):
        result = asyncio.run(loader(archive, Path(temp)))
        for actual, reference in zip(result, expected, strict=True):
            if isinstance(actual, list):
                for left, right in zip(actual, reference, strict=True):
                    assert left == right, (left, right)
            else:
                assert actual == reference
    print("Matched private approvals and schedules, disabled execution, expiry, isolation and reload")


if __name__ == "__main__":
    main()
