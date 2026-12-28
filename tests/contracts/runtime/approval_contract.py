"""Run identical plugin approvals with a private database and no transport or model."""

import argparse
import asyncio
from contextlib import chdir, nullcontext
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.reference import REFERENCE, copy_reference  # noqa: E402
from contracts.ai.ai_schedule_checks import approvals, check_guards, schedules  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402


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
        from gsuid_core.aps import start_scheduler, shutdown_scheduler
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
        from gsuid_core.ai_core.approval import AIApprovalRequest, prime_pending, has_pending
        from gsuid_core.ai_core import scheduled_task as reopened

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
