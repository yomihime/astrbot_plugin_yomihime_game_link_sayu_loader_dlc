"""Keep local record access bound to an active, directly awaited asyncio.gather.

The worker uses CPython's Task and gathering future. Observe the native join
without replacing its result, scheduling, exceptions or cancellation semantics.
"""

import asyncio
from dataclasses import dataclass
from functools import wraps
from inspect import iscoroutine
from weakref import WeakKeyDictionary, ref

import plugin_bindings


_native_gather = asyncio.gather
_admissions = WeakKeyDictionary()
_generation = None


@dataclass(frozen=True, eq=False)
class _Generation:
    runtime: ref


def current_generation():
    return _generation


@dataclass(frozen=True)
class _Join:
    runtime: ref
    delivery: ref
    parent: ref
    future: ref
    ancestor: object

    def live(self):
        delivery = self.delivery()
        if (
            delivery is None or not delivery.active or _generation is None
            or delivery.record_generation is not _generation
            or self.runtime() is not _generation.runtime()
        ):
            return False
        link = self
        while link is not None:
            future = link.future()
            parent = link.parent()
            if (parent is None or future is None or future.done() or parent.cancelling()
                    or getattr(future, "_cancel_requested", True)
                    or getattr(parent, "_fut_waiter", None) is not future):
                return False
            link = link.ancestor
        return True


class RecordOwner:
    """A per-operation ORM owner. The root delivery keeps all other ports."""

    writable = preferences = uid_read = uid_write = False
    account_records = True

    def __init__(self, join, delivery, task):
        self.join = join
        self.delivery = delivery
        self.caller = task
        self.task = task
        self.actor = delivery.actor
        self.adapter = delivery.adapter

    @property
    def active(self):
        return not self.caller.done() and not self.caller.cancelling() and self.join.live()


def record_owner(runtime, delivery, task):
    join = _admissions.get(task)
    if join is not None and join.runtime() is runtime and join.delivery() is delivery and join.live():
        return RecordOwner(join, delivery, task)
    return None


@wraps(_native_gather)
def _gather(*aws, return_exceptions=False):
    joined = _native_gather(*aws, return_exceptions=return_exceptions)
    delivery = plugin_bindings._current.get()
    if (delivery is None or not delivery.active or not delivery.account_records or delivery.writable
            or _generation is None or delivery.record_generation is not _generation):
        return joined
    import plugin_orm

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return joined
    task = asyncio.current_task(loop)
    runtime = plugin_orm._runtime
    if (loop.get_task_factory() is not None or type(task) is not asyncio.Task
            or runtime is None or runtime is not _generation.runtime()
            or plugin_orm._bound.get() is not None or runtime.writer_task is task):
        return joined
    ancestor = _admissions.get(task)
    if task is not delivery.task and not (
        ancestor is not None and ancestor.runtime() is runtime
        and ancestor.delivery() is delivery and ancestor.live()
    ):
        return joined
    # Native gather keeps its ordered inputs (including duplicate references).
    # Existing Tasks/Futures never receive an admission. An eager task which
    # runs before its parent starts waiting cannot acquire record access.
    children = getattr(joined, "_children", ())
    if len(children) == len(aws):
        link = _Join(ref(runtime), ref(delivery), ref(task), ref(joined), ancestor)
        for arg, child in zip(aws, children):
            if iscoroutine(arg) and type(child) is asyncio.Task and child.get_coro() is arg:
                _admissions[child] = link
    return joined


def install(runtime):
    global _generation
    _generation = _Generation(ref(runtime))
    if asyncio.gather is _native_gather:
        asyncio.gather = _gather


def retire(runtime):
    global _generation
    if _generation is not None and _generation.runtime() is runtime:
        _generation = None
