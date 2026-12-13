"""The native in-memory history index, scoped to the current delivery and generation."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from importlib import import_module
from pathlib import Path
import sys
import time

import plugin_bindings
from port_errors import Unsupported

_delivery = ContextVar("history_delivery", default=None)


class _View:
    """A callback cached at plugin import still resolves its partition on every call."""

    def __init__(self, store, index):
        self.store = store
        self.index = index

    def __getattr__(self, key):
        member = getattr(self.store.classes[self.index], key)
        if not callable(member):
            return member

        @wraps(member)
        def call(*args, **kwargs):
            value = self.store.current()[self.index]
            return getattr(value, key)(*args, **kwargs)

        return call


def _rights(owner):
    return (owner.active, owner.writable, owner.preferences, owner.uid_read, owner.uid_write, owner.account_records)


class HistoryStore:
    def __init__(self, orm, history, hub):
        self.orm = orm
        self.classes = history.HistoryManager, hub.HistoryHub
        self.partitions = {}
        self.manager, self.hub = _View(self, 0), _View(self, 1)
        self.next_sweep = 0

    def current(self):
        if not self.orm.live():
            raise Unsupported("history generation has stopped")
        task = asyncio.current_task()
        owner = plugin_bindings._current.get()
        lease = _delivery.get()
        if task is None or task.cancelling():
            raise Unsupported("history requires an active delivery")
        if lease is not None:
            store, caller, expected, key = lease
            if self is not store or caller is not task or owner is not expected:
                raise Unsupported("history belongs to a different delivery")
        elif owner and owner.active and owner.task is task:
            key = owner.adapter, owner.actor, _rights(owner)
        else:
            raise Unsupported("history requires the active owner task")
        now = time.monotonic()
        if now >= self.next_sweep:
            cutoff = now - self.classes[0].RETAIN_SECONDS
            for old, (last, _) in tuple(self.partitions.items()):
                if last < cutoff:
                    del self.partitions[old]
            self.next_sweep = now + 60
        if key in self.partitions:
            _, pair = self.partitions[key]
        else:
            manager, hub = (cls() for cls in self.classes)
            hub.bind_loop(asyncio.get_running_loop())
            pair = (manager, hub)
        self.partitions[key] = now, pair
        return pair

    @contextmanager
    def delivery(self, event):
        owner = plugin_bindings._current.get()
        if owner is not None and (
            owner.task is not asyncio.current_task() or owner.adapter != event.bot_id or owner.actor != event.user_id
        ):
            raise Unsupported("history delivery identity mismatch")
        key = (event.bot_id, event.user_id, event.bot_self_id, event.user_type, event.group_id,
               event.user_pm, _rights(owner) if owner else None)
        token = _delivery.set((self, asyncio.current_task(), owner, key))
        try:
            yield self
        finally:
            _delivery.reset(token)

    def record_inbound(self, event, commands):
        owner = plugin_bindings._current.get()
        # A credential-bearing delivery must not become retrievable through
        # the ordinary chat history or a later account operation.
        if (event.meta_event_type is not None or not event.user_id or not event.bot_id
                or (owner and owner.account_records)):
            return
        from gsuid_core.message_history.inbound import _record_inbound_history

        if _record_inbound_history(event) is not None and any(
            trigger.type in ("command", "fullmatch", "prefix")
            or (event.text and event.text.strip() in (trigger.head, trigger.keyword))
            for trigger in commands
        ):
            self.manager.mark_command_hit(event, str(event.msg_id) if event.msg_id else None)

    def retire(self):
        self.partitions.clear()


def install_history(orm):
    prefix = "gsuid_core.message_history"
    for key in tuple(sys.modules):
        if key == prefix or key.startswith(prefix + "."):
            del sys.modules[key]
    core = sys.modules["gsuid_core"]
    library = str(Path(__file__).parent / "history_ports")
    if library not in core.__path__:
        core.__path__.append(library)
    history = import_module(prefix)
    hub = import_module(prefix + ".hub")
    store = HistoryStore(orm, history, hub)
    history.manager._store = hub._store = orm.history = store
    core._history = store
    inbound = import_module(prefix + ".inbound")
    sys.modules["gsuid_core.utils.image.image_tools"].normalize_image_for_history = inbound.normalize_image_for_history
    sys.modules["gsuid_core.handler"]._record_inbound_history = inbound._record_inbound_history
    return store
