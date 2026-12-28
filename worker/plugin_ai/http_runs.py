"""Validate HTTP Agent identities against the calling private delivery."""

import asyncio

from plugin_ai.conversation import current, table
from plugin_ai.store import owner
from port_errors import Unsupported
from target_transport import current_reply


def caller():
    grant = owner(write=True)
    if grant.account_records:
        raise Unsupported("HTTP Agent cannot use an account operation")
    return grant


def session(session_id, key_id=None):
    from gsuid_core.ai_core.http_agent.protocol import HTTP_AGENT_WS_BOT_ID, normalize_client_session

    grant = caller()
    parts = session_id.split(":", 4)
    if (len(parts) != 5 or parts[:2] != [HTTP_AGENT_WS_BOT_ID, grant.adapter]
            or parts[3:] != ["private", grant.actor]):
        raise Unsupported("HTTP Agent requires the current private session")
    receiver = parts[2]
    route = current_reply()
    if route is not None and (
        route.task is not grant.task or route.group
        or (route.actor, route.adapter, route.receiver) != (grant.actor, grant.adapter, receiver)
    ):
        raise Unsupported("HTTP Agent session differs from the command")
    if key_id is None:
        key_id, _, client = receiver.partition("_")
    else:
        client = receiver.removeprefix(key_id + "_")
    if not key_id or receiver != f"{key_id}_{client}" or normalize_client_session(client) != client:
        raise Unsupported("invalid HTTP Agent session identity")
    return grant


def check_key(session_id, key):
    grant = session(session_id, key["key_id"])
    if key.get("revoked") or (key["user_id"], key["bot_id"]) != (grant.actor, grant.adapter):
        raise Unsupported("HTTP Agent key does not match the private owner")


def check_event(bot, event):
    from gsuid_core.ai_core.http_agent.capture_bot import CaptureBot
    from plugin_ai.proactive import check_session_target

    session(event.session_id)
    if (not isinstance(bot, CaptureBot) or bot.ev is not event or event.user_type != "direct"
            or event.group_id or event.user_pm != 6):
        raise Unsupported("HTTP Agent requires a matching local capture event")
    check_session_target(event)


def register(run, runs):
    from plugin_bindings import _current

    grant = session(run.agent_session_id, run.key_id)
    task = run.turn_task
    if (not run.run_id or run.run_id in runs or type(task) is not asyncio.Task or task is grant.task
            or task.get_loop() is not asyncio.get_running_loop() or task.get_context().get(_current) is not grant):
        raise Unsupported("HTTP Agent requires a new run with a local child task")
    # ActiveRun is mutable. Keep the admitted task independently of that object.
    table(__name__, "turns", {})[run.run_id] = (task, run.agent_session_id, run.key_id)
    tasks = current().tasks
    tasks.add(task)
    task.add_done_callback(tasks.discard)


def lookup(run_id, runs, *, discard=False):
    caller()
    run = runs.get(run_id)
    if run is None:
        return
    turns = table(__name__, "turns", {})
    task, sid, key_id = turns[run_id]
    session(sid, key_id)
    if (run.run_id != run_id or run.turn_task is not task or run.agent_session_id != sid or run.key_id != key_id):
        raise Unsupported("HTTP Agent run identity changed after registration")
    if discard:
        del turns[run_id]
