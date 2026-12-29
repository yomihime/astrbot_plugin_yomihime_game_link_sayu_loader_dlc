"""History, optional message cache and counters scoped to the delivery and generation."""

import asyncio
from contextlib import ExitStack, contextmanager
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
        self.stopping = False
        self.new_statistics = import_module("gsuid_core.message_history.statistics").new_state
        self.unbound_statistics = self.new_statistics()
        self.manager, self.hub = _View(self, 0), _View(self, 1)
        self.next_sweep = 0

    def statistics(self):
        if self.partition(allow_unbound=True) is None:
            return self.unbound_statistics
        manager, _ = self.current()
        if "_statistics" not in vars(manager):
            manager._statistics = self.new_statistics()
        return manager._statistics

    def partition(self, *, allow_unbound=False):
        if not self.orm.live():
            raise Unsupported("history generation has stopped")
        owner = plugin_bindings._current.get()
        lease = _delivery.get()
        if allow_unbound and lease is None and owner is None:
            return None
        task = asyncio.current_task()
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
        return key

    def current(self):
        key = self.partition()
        now = time.monotonic()
        if now >= self.next_sweep:
            cutoff = now - self.classes[0].RETAIN_SECONDS
            for old, (last, pair) in tuple(self.partitions.items()):
                if last < cutoff:
                    from plugin_ai.conversation import expire

                    expire(pair[0])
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

    def record_inbound(self, event):
        owner = plugin_bindings._current.get()
        # A credential-bearing delivery must not become retrievable through
        # the ordinary chat history or a later account operation.
        if (event.meta_event_type is not None or not event.user_id or not event.bot_id
                or (owner and owner.account_records)):
            return
        from gsuid_core.message_history.inbound import _record_inbound_history

        return _record_inbound_history(event)

    def mark_commands(self, event, commands):
        if any(
            trigger.type in ("command", "fullmatch", "prefix")
            or (event.text and event.text.strip() in (trigger.head, trigger.keyword))
            for trigger in commands
        ):
            self.manager.mark_command_hit(event, str(event.msg_id) if event.msg_id else None)

    def prepare_commands(self, record, commands):
        from gsuid_core.ai_core.command_aside.capture import trigger_command_key

        by_route = {route: trigger_command_key(route) for route in commands}
        if record is not None and by_route:
            previous = record.metadata.get("command_keys")
            keys = previous if isinstance(previous, list) else []
            record.metadata["command_keys"] = list(dict.fromkeys([*keys, *by_route.values()]))
        return by_route

    @contextmanager
    def command(self, record, bot, event):
        from gsuid_core.ai_core.command_aside import capture
        from gsuid_core.message_history.outbound import record_reply
        from gsuid_core.models import Message

        def segments(parts):
            for part in parts:
                if "node" in part:
                    yield Message("node", list(segments(part["node"])))
                elif "image" in part:
                    yield Message("image", "base64://" + part["image"])
                elif "file" in part:
                    yield Message("file", part["file"])
                elif "audio" in part:
                    yield Message("record", "base64://" + part["audio"])
                elif "video" in part:
                    yield Message("video", "base64://" + part["video"])
                elif "mention_sender" in part:
                    yield Message("at", event.user_id)
                elif "quote_command" in part:
                    yield Message("reply", event.msg_id)
                else:
                    yield Message("text", part["text"])

        def followup(incoming):
            self.partition()
            self.record_inbound(incoming)
            from gsuid_core.global_val import get_platform_val

            get_platform_val(incoming.real_bot_id, incoming.bot_self_id)["receive"] += 1

        def admission(incoming):
            # The adapter owns the follow-up task. Use the validated event
            # after normalization of the direct conversation's group ID.
            self.partition()
            with self.delivery(incoming):
                if self.partition() != partition:
                    raise Unsupported("reply outside its original history partition")
                followup(incoming)

        def reply(message, parts, metadata, *, sender_id):
            self.partition()
            capture.note_outbound(message)
            recipient = event.user_id if event.user_type == "direct" else event.group_id
            converted = parts if all(isinstance(p, Message) for p in parts) else list(segments(parts))
            record_reply(event.WS_BOT_ID, message, event.user_type, recipient,
                         event.real_bot_id, event.bot_self_id, sender_id, converted, metadata)

        if record is not None:
            bot._record_reply = reply
            if getattr(bot._interaction, "record_on_admission", False):
                partition = self.partition()
                bot._record_admission = admission
            else:
                bot._record_followup = followup
        try:
            yield
        finally:
            bot._record_reply = None
            bot._record_admission = bot._record_followup = None

    async def stop_conversations(self):
        from plugin_ai.conversation import expire

        pending = set()
        try:
            with ExitStack() as close:
                for _, (manager, _) in self.partitions.values():
                    close.callback(expire, manager, pending)
        finally:
            self.stopping = True
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    def retire(self):
        self.partitions.clear()


def install_statistics(module, store):
    from plugin_segments import _TrafficMap, _TrafficSet

    stats = import_module("gsuid_core.message_history.statistics")
    for name in ("CoreTraffic", "CoreDataAnalysis", "CoreDataSummary", "BotTraffic",
                 "AnalysisDirtyKey", "SummaryFingerprint", "TrafficFingerprint", "platform_val"):
        setattr(module, name, getattr(stats, name))
    store.orm.partition_models["traffic"] = frozenset({stats.CoreTraffic, stats.CoreDataAnalysis, stats.CoreDataSummary})
    for name in ("bot_traffic", "bot_summary_saved"):
        setattr(module, name, _TrafficMap(module, name))
    for name in ("bot_loaded", "bot_load_failed"):
        setattr(module, name, _TrafficSet(module, name))

    def scoped(name):
        @wraps(getattr(store.unbound_statistics, name))
        async def call(*args, **kwargs):
            return await getattr(store.statistics(), name)(*args, **kwargs)
        return call

    for name in ("save_all_global_val", "load_all_global_val", "save_global_val", "rollover_global_val",
                 "get_sp_val", "save_bot_max_qps", "load_bot_max_qps", "trans_database_to_val"):
        setattr(module, name, scoped(name))


def install_history(orm):
    from plugin_history_cache import HistoryCache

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
    store.cache = HistoryCache(store, import_module(prefix + ".cache"))
    history.manager._store = hub._store = orm.history = store
    core._history = store
    core.global_val._history = store
    install_statistics(core.global_val, store)
    traffic = import_module(prefix + ".traffic")
    core.handler.count_data = traffic.count_data
    core.global_val.DataType = core.handler.DataType = traffic.DataType
    inbound = import_module(prefix + ".inbound")
    sys.modules["gsuid_core.utils.image.image_tools"].normalize_image_for_history = inbound.normalize_image_for_history
    sys.modules["gsuid_core.handler"]._record_inbound_history = inbound._record_inbound_history
    return store
