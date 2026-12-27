"""Native session files and DM preferences under the active delivery's authority."""

from contextlib import ExitStack, contextmanager
import os
from pathlib import Path

from plugin_ai.conversation import current, service
from plugin_ai.files import PrivateFolder
from plugin_ai.store import owner
from port_errors import Unsupported


def require_identity(user_id, bot_id="", *, write=False):
    grant = owner(write=write)
    if grant.actor != user_id or bot_id and grant.adapter != bot_id:
        raise Unsupported("the DM target differs from the active owner")
    return grant


def has_private_preferences(user_id, bot_id):
    """Public persona routing can see deployments, never another owner's leases."""
    from plugin_bindings import _current

    grant = _current.get()
    if grant is None or not grant.uid_read or not grant.active:
        return False
    return grant.actor == user_id and grant.adapter == bot_id


def lease_file(root, *, write=False):
    folder = PrivateFolder(root, "dm", owner(write=write))
    path = folder.checked(folder.path / "dm_leases.json")
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
        folder.checked(path.with_suffix(".tmp"))
    return path


class SessionFiles:
    """Keep native log rotation within one history partition, including its timers."""

    def __init__(self):
        from gsuid_core.data_store import AI_CORE_PATH

        grant = owner(write=True)
        if grant.account_records:
            raise Unsupported("session logs cannot capture an account command")
        self.scope = current()
        self.folder = PrivateFolder(AI_CORE_PATH, "session_logs", grant)
        self.logs = set()
        self.scope.shutdown.callback(self.close)

    def close(self):
        with ExitStack() as close:
            for log in tuple(self.logs):
                close.callback(log.close)

    def path(self, child=""):
        return self.checked(self.folder.path / child)

    def checked(self, path):
        self.scope.require_current()
        return self.folder.checked(path)

    @contextmanager
    def scan(self, path):
        def verified(entries):
            for item in entries:
                self.checked(Path(item.path))
                yield item

        with os.scandir(self.checked(path)) as entries:
            yield verified(entries)

    def start(self, coro):
        return self.scope.start(coro)


def log_files():
    return service(SessionFiles)


def require_session(session_id):
    if not isinstance(session_id, str) or any(c in session_id for c in ("\\", "\0")):
        raise Unsupported("unsupported session file identifier")
    return log_files()


def check_session_target(event, session_id=None):
    from target_transport import current_reply, require_reply

    grant = require_identity(event.user_id, event.bot_id, write=True)
    if grant.account_records or session_id is not None and session_id != event.session_id:
        raise Unsupported("session is outside the private command")
    route = current_reply()
    if route is not None:
        require_reply(route, event, event.user_type, event.group_id or event.user_id)
    elif event.group_id:
        raise Unsupported("group context requires the matching command")


def check_dynamic_target(user_id, bot_id, group_id, event, ctx, bot=None):
    """Check the selected conversation both before and after plugin hooks."""
    from target_transport import current_reply

    grant = require_identity(user_id, bot_id, write=True)
    route = current_reply()
    target = (user_id, bot_id, group_id or "")
    if grant.account_records or bot_id != grant.adapter:
        raise Unsupported("the context requires a non-account command on this adapter")
    if route is None:
        if group_id:
            raise Unsupported("group context requires the matching command")
    elif (route.actor, route.adapter, route.group) != target:
        raise Unsupported("the context differs from the active command")
    for ev in (event, getattr(ctx, "ev", None), getattr(bot, "ev", None),
               getattr(getattr(ctx, "bot", None), "ev", None)):
        if ev is not None:
            if (ev.user_id, ev.bot_id, ev.group_id or "") != target:
                raise Unsupported("bound event differs from the requested context")
            check_session_target(ev)


async def context_blocks(*jobs, return_exceptions):
    """Run each projection on the caller task that owns the database transaction."""
    results = []
    try:
        for job in jobs:
            try:
                results.append(await job)
            except Unsupported:
                raise
            except Exception as error:
                if not return_exceptions:
                    raise
                results.append(error)
        return results
    finally:
        for job in jobs:
            job.close()
