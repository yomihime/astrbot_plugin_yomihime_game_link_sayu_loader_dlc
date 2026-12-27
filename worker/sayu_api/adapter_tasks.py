"""Plugin-enqueued TaskContext work on a single GsCore adapter.

Host commands stay on the YGL dispatch path. Background work never inherits
the submitting command's account, dialogue or delivery permissions.
"""

import asyncio
from contextlib import contextmanager
from contextvars import Context
import inspect
import time

from plugin_messages import TaskContext
from port_errors import Unsupported


@contextmanager
def callback_traffic(traffic, created, name):
    """Track a queued callback, including its wait, through failure or cancellation."""
    started = time.perf_counter()
    traffic["req"] += 1
    try:
        traffic["max_qps"] = max(traffic["max_qps"], traffic["req"])
        yield
    finally:
        ended = time.perf_counter()
        traffic["req"] -= 1
        traffic["total_count"] += 1
        traffic["total_time"] += ended - created
        for key, duration in (
            ("max_runtime", ended - started),
            ("max_wait_time", started - created),
            ("max_time", ended - created),
        ):
            traffic[key] = max(traffic[key], duration)
        traffic["max_runtime_func"] = name


def _dispose(awaitable):
    if inspect.iscoroutine(awaitable):
        awaitable.close()
    elif isinstance(awaitable, asyncio.Future):
        awaitable.cancel()


class TaskQueue(asyncio.PriorityQueue):
    def __init__(self, bot):
        super().__init__()
        self.owner = bot

    def put_nowait(self, item):
        if not isinstance(item, TaskContext) or not inspect.isawaitable(item.coro):
            raise TypeError("expected an awaitable TaskContext")
        if type(item.priority) is not int:
            _dispose(item.coro)
            raise TypeError("expected an integer priority")
        if self.owner.stopping:
            _dispose(item.coro)
            raise Unsupported("adapter queue has stopped")
        super().put_nowait(item)


class AdapterTasks:
    def __init__(self):
        from gsuid_core.bot import command_semaphore

        self.queue = TaskQueue(self)
        self.sem = asyncio.Semaphore(command_semaphore)
        self._local_replies = {}
        self._echo_seq = 0
        self._supports_recall = None
        self._recall_waiters = {}
        self._send_queue = asyncio.Queue()
        self._send_task = self._consumer = None
        self._executing = set()
        self._closed = False
        self._shutdown_event = None

    @property
    def stopping(self):
        return self._closed or (self._shutdown_event is not None and self._shutdown_event.is_set())

    def _storage(self):
        from plugin_orm import _runtime

        if self.stopping:
            raise Unsupported("adapter has stopped")
        if _runtime is None or _runtime.history.partition(allow_unbound=True) is None:
            return self._local_replies
        manager, _ = _runtime.history.current()
        return vars(manager).setdefault("_adapter_replies", {}).setdefault(self, {})

    @property
    def send_dict(self):
        return self._storage().setdefault("replies", {})

    @property
    def _echo_records(self):
        return self._storage().setdefault("echo", {})

    def _register_echo_record(self, echo, record):
        table = self._echo_records
        if len(table) >= 1000:
            for key in tuple(table)[:200]:
                del table[key]
        table[echo] = record

    def _start_queues(self):
        if self.stopping:
            raise Unsupported("adapter has stopped")
        if self._consumer is None or self._consumer.done():
            self._consumer = asyncio.create_task(self._process(), context=Context())
        self.start_send_worker()

    def _stop_queues(self):
        self._closed = True
        pending = {
            task for task in (self._consumer, self._send_task, *self._executing)
            if task is not None and not task.done() and task is not asyncio.current_task()
        }
        for task in pending:
            task.cancel()
        self.clear_send_queue()
        self._local_replies.clear()
        for waiter in self._recall_waiters.values():
            waiter.cancel()
        self._recall_waiters.clear()
        while not self.queue.empty():
            _dispose(self.queue.get_nowait().coro)
            self.queue.task_done()
        return pending

    async def _process(self, shutdown_event=None):
        while not self.stopping and not (shutdown_event and shutdown_event.is_set()):
            try:
                async with asyncio.timeout(1):
                    ctx = await self.queue.get()
            except TimeoutError:
                continue
            scheduled = acquired = False
            try:
                await self.sem.acquire()
                acquired = True
                if self.stopping or (shutdown_event and shutdown_event.is_set()):
                    return
                task = asyncio.create_task(self._safe_run(ctx), context=Context())
                self._executing.add(task)
                task.add_done_callback(lambda done, ctx=ctx: self._complete(done, ctx))
                scheduled = True
            finally:
                if not scheduled:
                    if acquired:
                        self.sem.release()
                    _dispose(ctx.coro)
                    self.queue.task_done()

    def _complete(self, task, ctx):
        self._executing.discard(task)
        self.sem.release()
        self.queue.task_done()
        if task.cancelled():
            # A coroutine cancelled before its first instruction has no finally.
            _dispose(ctx.coro)
        elif task.exception() is not None:
            from plugin_logger import logger

            logger.error("adapter callback failed", error=type(task.exception()).__name__)

    async def _safe_run(self, ctx):
        from gsuid_core import bot

        if self.stopping:
            _dispose(ctx.coro)
            return
        trace = ctx.trace_context
        with callback_traffic(bot.bot_traffic, ctx.create_time, ctx.name):
            try:
                if trace is not None:
                    bot.trace_collector.start_trace(trace)
                    bot.bind_trace_context(trace)
                await ctx.coro
            finally:
                _dispose(ctx.coro)
                if trace is not None:
                    bot.clear_trace_context()
                    bot.trace_collector.finalize_trace(trace.trace_id)

    def start_send_worker(self):
        if self.stopping:
            raise Unsupported("adapter has stopped")
        if self._send_task is None or self._send_task.done():
            self._send_task = asyncio.create_task(self._send_worker(), context=Context())

    def clear_send_queue(self):
        dropped = 0
        while not self._send_queue.empty():
            _dispose(self._send_queue.get_nowait())
            self._send_queue.task_done()
            dropped += 1
        return dropped

    async def _enqueue_send(self, coro):
        if self.stopping:
            _dispose(coro)
            raise Unsupported("adapter send queue has stopped")
        self._send_queue.put_nowait(coro)

    async def _send_worker(self):
        from starlette.websockets import WebSocketState
        from plugin_logger import logger

        while not self.stopping:
            try:
                async with asyncio.timeout(1):
                    coro = await self._send_queue.get()
            except TimeoutError:
                continue
            try:
                while self.bot is None or self.bot.application_state != WebSocketState.CONNECTED:
                    if self.stopping:
                        return
                    await asyncio.sleep(2.0)
                if self.stopping:
                    return
                await coro
            except Exception as error:
                logger.error("adapter send failed", error=type(error).__name__)
            finally:
                _dispose(coro)
                self._send_queue.task_done()

    async def wait_task(self, task_id, task_event):
        await asyncio.wait_for(task_event.wait(), timeout=20)
        return self.send_dict.pop(task_id)
