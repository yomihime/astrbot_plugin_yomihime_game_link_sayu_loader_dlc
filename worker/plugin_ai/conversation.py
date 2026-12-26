"""Short-lived AI state uses the same identity and lifetime as message history."""

import asyncio
from contextlib import ExitStack, contextmanager
from contextvars import Context, ContextVar

from port_errors import Unsupported


_background = ContextVar("private_conversation", default=None)


class ConversationState:
    def __init__(self, store, manager):
        self.store = store
        self.manager = manager
        self.services = {}
        self.tasks = set()
        self.shutdown = ExitStack()
        self.closed = False

    def check(self):
        if self.closed or self.store.stopping or not self.store.orm.live():
            raise Unsupported("conversation has stopped")

    def require_current(self):
        self.check()
        if self is not current():
            raise Unsupported("conversation belongs to another history partition")

    def history(self):
        self.require_current()
        return self.manager

    @contextmanager
    def enter(self):
        # This grants access to the pending turn's local AI state only. It
        # never reinstates the delivery's database, account or reply scope.
        self.check()
        token = _background.set((asyncio.current_task(), self))
        try:
            yield
        finally:
            _background.reset(token)

    def start(self, coroutine):
        async def run():
            with self.enter():
                return await coroutine

        def finished(task):
            self.tasks.discard(task)
            coroutine.close()
            if not task.cancelled() and task.exception() is not None:
                from plugin_logger import logger

                logger.error("conversation task failed", error=type(task.exception()).__name__)

        try:
            self.check()
            task = asyncio.create_task(run(), context=Context())
        except BaseException:
            coroutine.close()
            raise
        self.tasks.add(task)
        task.add_done_callback(finished)
        return task

    def close(self, pending):
        if self.closed:
            return
        try:
            with self.enter():
                self.shutdown.close()
        finally:
            self.closed = True
            for task in self.tasks:
                if not task.done() and task is not asyncio.current_task():
                    task.cancel()
                    if pending is not None:
                        pending.add(task)
            self.services.clear()


class ScopedEvidence:
    """A cached native evidence object must not follow its caller to a new user."""

    __slots__ = ("_scope",)

    def __post_init__(self):
        self._scope = current()

    def __getattribute__(self, name):
        if name in ("observations", "invalidations"):
            self._scope.require_current()
        return object.__getattribute__(self, name)

    def __setattr__(self, name, value):
        if name in ("observations", "invalidations") and hasattr(self, "_scope"):
            self._scope.require_current()
        object.__setattr__(self, name, value)


def current():
    from gsuid_core import ai_core
    from plugin_orm import _runtime

    ai_core.check_active()
    inherited = _background.get()
    if inherited is None:
        store = _runtime.history
        manager, _ = store.current()
        if "_ai_state" not in vars(manager):
            manager._ai_state = ConversationState(store, manager)
        state = manager._ai_state
    else:
        task, state = inherited
        if task is not asyncio.current_task() or state.store is not _runtime.history:
            raise Unsupported("background conversation belongs to another task")
    state.check()
    return state


def parent_session(session_id):
    """A detached tool has no parent. Expired or inherited deliveries still fail."""
    from gsuid_core.ai_core.session_registry import get_ai_session_registry
    from plugin_orm import _runtime

    if _background.get() is None and _runtime.history.partition(allow_unbound=True) is None:
        return None
    return get_ai_session_registry().get_ai_session(session_id)


def service(factory):
    state = current()
    if factory not in state.services:
        state.services[factory] = factory()
    return state.services[factory]


def independent_channel(connection):
    """A plugin's own live adapter can outlive a command. The YGL reply handle cannot."""
    from plugin_gss import _Bot
    from sayu_api.connection import CommandChannel

    if connection is None or isinstance(connection, _Bot):
        return False
    transport = getattr(connection, "bot", None)
    return transport is not None and not isinstance(transport, CommandChannel)


def tool_scope(deps):
    from plugin_ai.store import owner
    from target_transport import current_reply

    caller = owner()
    event = deps.ev
    route = current_reply()
    if (caller.account_records or caller.actor != event.user_id or caller.adapter != event.bot_id
            or (route is None and event.group_id) or (route is not None and not route.matches(event))
            or (deps.parent_session_id and deps.parent_session_id != event.session_id)):
        raise Unsupported("background tool requires the current conversation")
    return current()


def expire(manager, pending=None):
    state = vars(manager).get("_ai_state")
    if state is not None:
        state.close(pending)


def table(module, name, template):
    tables = current().services
    key = (module, name)
    if key not in tables:
        tables[key] = template.copy()
    return tables[key]
