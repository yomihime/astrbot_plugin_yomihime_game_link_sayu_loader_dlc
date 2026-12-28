"""Replay a completed private GET only after a fresh owner and host check."""

import asyncio
from contextvars import Context, ContextVar
from dataclasses import dataclass, field
from functools import wraps
from time import monotonic

from plugin_mys_cache import _argument_key, cache_decorator


_call = ContextVar("player_call_cache", default=None)


@dataclass(frozen=True, repr=False)
class _Read:
    fingerprint: bytes
    receipt: str
    expires: float
    body: bytes


class SavedReads:
    """Bounded worker memory. Never keep a delivery, model, credential or callback."""

    def __init__(self):
        self._items = {}
        self._timers = {}
        self._retired = False

    def close(self):
        self._retired = True
        self.clear()

    def forget(self, key):
        self._items.pop(key, None)
        timer = self._timers.pop(key, None)
        if timer is not None:
            timer.cancel()

    def clear(self):
        for key in tuple(self._items):
            self.forget(key)

    def take(self, key):
        item = self._items.get(key)
        self.forget(key)
        if item and item.expires > monotonic():
            return item
        return None

    def put(self, key, item):
        self.forget(key)
        remaining = item.expires - monotonic()
        if self._retired or remaining <= 0 or len(item.body) > 256 * 1024:
            return
        if len(self._items) >= 16:
            self.forget(next(iter(self._items)))
        self._items[key] = item
        self._timers[key] = asyncio.get_running_loop().call_later(
            remaining, self.forget, key, context=Context()
        )


@dataclass(repr=False)
class _Call:
    owner: object
    grant: object
    expires: float
    previous: _Read | None
    task: object = field(default_factory=asyncio.current_task)
    frame: dict | None = None
    guard: object = None
    selection: object = None
    receipt: str | None = None
    read: _Read | None = None
    value: object = None
    eligible: bool = True

    async def current(self):
        return await self.guard() and (self.selection is None or await self.selection())

    async def reusable(self, lease, *, resolving=False):
        import plugin_bindings
        from player_http import MissingPlayerAuthority, _exchange, session_owner
        from plugin_mys import _current_account

        if (
            self.task is not asyncio.current_task()
            or self.owner is not plugin_bindings._current.get()
            or not resolving and self.grant is not _current_account.get()
            or self.grant is not None and not self.grant.active
        ):
            return False
        session_owner(lease)
        if self.expires < monotonic():
            return False
        if not await self.current():
            if resolving:
                raise MissingPlayerAuthority()
            return False
        approved = await _exchange(
            lease, self.frame["player_get"], {**self.frame, "verify_read": self.receipt},
        )
        session_owner(lease)
        if type(approved) is not bool:
            raise MissingPlayerAuthority()
        if not await self.current():
            if resolving:
                raise MissingPlayerAuthority()
            return False
        if not approved:
            return False
        session_owner(lease)
        return self.expires >= monotonic() and self.eligible


def guard_selection(check):
    """Recheck an implicit credential without invoking the plugin override again."""
    call = _call.get()
    if call is None:
        return
    if call.task is not asyncio.current_task() or call.selection is not None:
        call.eligible = False
        return
    call.selection = check


def invalidate(lease):
    for entry in lease.reads.values():
        entry.eligible = False
    lease.reads.clear()
    if lease.saved_reads is not None:
        lease.saved_reads.clear()
    call = _call.get()
    if call is not None:
        call.eligible = False


def accept_receipt(receipt):
    call = _call.get()
    if call is None or call.task is not asyncio.current_task():
        from player_http import PlayerReadFailed

        raise PlayerReadFailed()
    call.receipt = receipt


def discard_body():
    """A malformed GET can have a cached error result, never a reusable body."""
    call = _call.get()
    if call is not None:
        call.read = None


async def fetch(lease, frame, guard):
    from player_http import _exchange

    call = _call.get()
    if call is not None and (
        call.task is not asyncio.current_task() or guard is None or "role_json" in frame
        or (call.frame is not None and call.frame != frame)
    ):
        call.eligible = False
    source = frame["player_get"]
    if call is None or not call.eligible:
        return await _exchange(lease, source, frame)
    call.frame, call.guard = frame, guard
    fingerprint = _argument_key((frame,), {})
    previous, call.previous = call.previous, None
    if previous is not None and previous.fingerprint == fingerprint:
        call.receipt = previous.receipt
        # A new invocation has already selected its row under a new nested lease.
        if await call.reusable(lease, resolving=True) and previous.expires > monotonic():
            call.read = previous
            call.expires = min(call.expires, previous.expires)
            return previous.body
    call.receipt = None
    body = await _exchange(lease, source, {**frame, "remember": True})
    if call.selection is not None and not await call.selection():
        from player_http import MissingPlayerAuthority

        raise MissingPlayerAuthority()
    if call.receipt is not None:
        # Issuer material lasts at most one minute. The host can reject it earlier.
        call.read = _Read(fingerprint, call.receipt, min(call.expires, monotonic() + 60), body)
    return body


def cache_player_calls(seconds, *, local=False):
    """Keep object identity within a call and re-resolve stored roles across calls."""
    def decorate(func):
        direct = cache_decorator(seconds)(func) if local else func

        @wraps(func)
        async def invoke(*args, **kwargs):
            import plugin_bindings
            from player_http import _current
            from plugin_mys import _current_account

            lease = _current.get()
            if lease is None:
                return await direct(*args, **kwargs)
            parent = _call.get()
            if parent is not None:
                # One receipt cannot certify a composition of independent reads.
                parent.eligible = False
            key = lease.module, lease.adapter, lease.actor, func, _argument_key(args, kwargs)
            entry = lease.reads.get(key)
            if entry is not None and await entry.reusable(lease):
                return entry.value
            lease.reads.pop(key, None)
            store = lease.saved_reads
            previous = store.take(key) if store is not None else None
            call = _Call(
                plugin_bindings._current.get(), _current_account.get(), monotonic() + seconds,
                previous if entry is None else None,
            )
            token = _call.set(call)
            try:
                result = await func(*args, **kwargs)
                if (
                    result is not None and call.eligible and call.receipt is not None
                    and lease.task is not None and lease is _current.get()
                ):
                    call.value = result
                    lease.reads[key] = call
                    if len(lease.reads) > 16:
                        lease.reads.pop(next(iter(lease.reads)))
                    if store is not None and call.read is not None:
                        store.put(key, call.read)
                return result
            finally:
                _call.reset(token)

        return invoke

    return decorate


def gs_cache(expire_time=3600):
    return cache_player_calls(expire_time, local=True)
