"""Batch already-admitted history rows without inheriting a chat or account session."""

import asyncio
from collections import deque
from contextvars import Context
from dataclasses import dataclass
import json
import logging

import plugin_bindings
from port_errors import Unsupported

logger = logging.getLogger("sayu.history")


@dataclass
class _Batch:
    key: tuple
    task: asyncio.Task
    active: bool = True
    account_records = False
    writable = False


class HistoryCache:
    def __init__(self, history, module):
        self.history = history
        self.api = module
        self.loop = self.worker = self.batch = None
        self.closed = False
        self.pending = deque()
        self.cleanup = {}
        self.wake = asyncio.Event()
        module.enqueue = self.enqueue
        module.bind_loop = self.bind_loop
        history.orm.partition_models["messages"] = frozenset({module.CoreMessageCache, module.CoreMessageCacheSession})

    def bind_loop(self, loop):
        if (self.closed or not self.history.orm.live() or loop is not asyncio.get_running_loop()
                or self.loop is not None and self.loop is not loop):
            raise Unsupported("history cache requires its generation's event loop")
        self.loop = loop

    def authorize(self, read_only):
        if self.closed or not self.history.orm.live():
            raise Unsupported("history cache generation has stopped")
        if self.batch is not None and self.batch.task is asyncio.current_task():
            return self.batch.key, self.batch
        owner = plugin_bindings._current.get()
        if (owner is None or not owner.active or owner.task is not asyncio.current_task()
                or owner.account_records or not (owner.preferences or owner.writable)):
            raise Unsupported("history cache requires an ordinary private storage grant")
        key = self.history.partition()
        if len(key) > 3 and (key[3] != "direct" or key[4]):
            raise Unsupported("shared conversation caching is not authorized")
        if not read_only and not (self.api.cache_enabled() or owner.writable):
            raise Unsupported("message caching is disabled")
        return key, owner

    def record(self, event, record, segments):
        if not self.api.cache_enabled():
            return
        try:
            self.authorize(False)
        except Unsupported:
            # Memory-only deliveries must still work when caching is enabled
            # for other, private, deliveries in this profile.
            logger.debug("Message excluded from private history cache by delivery scope")
            return
        self.enqueue(self.api.payload_from_record(event, record, segments))

    def enqueue(self, payload):
        if not self.api.cache_enabled():
            return
        key, _ = self.authorize(False)
        if self.loop is not asyncio.get_running_loop():
            raise Unsupported("history cache has no active event loop")
        if len(self.pending) >= self.api._QUEUE_MAX:
            logger.debug("Message cache queue full")
            return
        # Do not carry mutable plugin objects or user callbacks to the writer.
        self.pending.append((key, json.dumps(payload, ensure_ascii=False)))
        self._signal()

    def watch(self, key):
        # A reopened partition may be read without receiving a new message.
        if key not in self.cleanup and self.api.cache_enabled():
            if self.loop is not asyncio.get_running_loop():
                raise Unsupported("history cache has no active event loop")
            self.cleanup[key] = self.loop.time() + self.api._FLUSH_INTERVAL
            self._signal()

    def _signal(self):
        self.wake.set()
        if self.worker is None or self.worker.done():
            self.worker = self.loop.create_task(self._consume(), name="message-cache-writer", context=Context())

    async def _consume(self):
        while (self.pending or self.cleanup) and not self.closed:
            if not self.pending:
                # Idle caches must also expire. Only visit partitions for
                # which this generation has already accepted a delivery.
                self.wake.clear()
                try:
                    async with asyncio.timeout_at(min(self.cleanup.values())):
                        await self.wake.wait()
                except TimeoutError:
                    pass
            await self._flush()

    async def _flush(self):
        # Release the contents of this batch before sleeping for retention.
        grouped = {}
        for _ in range(min(len(self.pending), self.api._FLUSH_BATCH)):
            key, payload = self.pending.popleft()
            grouped.setdefault(key, []).append(json.loads(payload))
        for key, deadline in self.cleanup.items():
            if deadline <= self.loop.time():
                grouped.setdefault(key, [])
        for key, rows in grouped.items():
            if self.closed or not self.history.orm.live():
                return
            self.batch = _Batch(key, asyncio.current_task())
            try:
                if rows:
                    await self.api.CoreMessageCache.batch_insert(rows)
                now = self.loop.time()
                if self.cleanup.get(key, 0) <= now:
                    self.cleanup.pop(key, None)
                    if self.api.cache_enabled():
                        await self.api.purge_expired()
                        if await self.api.CoreMessageCache.count_all():
                            self.cleanup[key] = now + self.api._CLEANUP_INTERVAL
            except Exception as error:
                # Database exceptions can contain message contents.
                logger.warning("Message cache operation failed (%s)", type(error).__name__)
                self.cleanup[key] = self.loop.time() + self.api._CLEANUP_INTERVAL
            finally:
                self.batch.active = False
                self.batch = None

    def stop(self):
        self.closed = True
        self.pending.clear()
        self.cleanup.clear()
        if self.worker is not None:
            self.worker.cancel()

    async def close(self):
        if not self.closed:
            self.stop()
        if self.worker is not None:
            await asyncio.gather(self.worker, return_exceptions=True)
