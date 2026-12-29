"""Bind one immutable worker and upstream source tree to a YGL module generation."""

import asyncio
import json
import os
import tempfile
from contextvars import Context
from pathlib import Path

from .. import _api_v2 as ygl
from . import runtime
from .bridge import OwnerDialogue, bind_invocation
from .events import profile_salt, project_event
from .commands import Command, ERRORS, UnsupportedProjection, text_blocks
from .notifications import NotificationCommand
from .plugins import PluginRegistry
from .service_reads import ServiceProvider
from .process import (
    MAX_REPLY, cleanup_generation, close_worker, finish_cleanup, read_frame, spawn, stage,
)

# Keep host-side imports available to SDK integrations.
from .anonymous_http import AnonymousReads
from .anonymous_sources import PROFILE_MODULES, route_for_read
from .player_http import PlayerReads
from .player_sources import FORM_BINDINGS, FORM_CAPABILITY, PLAYER_BINDINGS


WORKERS = runtime.WORKERS
# Prepare dependencies only for an already slow IPC exchange in the final
# seconds of the host's budget. Neither value changes the actual deadline.
PREPARE_LEAD = 3.0
SLOW_EXCHANGE = 1.0
RECYCLE_CHECK_INTERVAL = 1.0


def _needs_replacement(process):
    session = getattr(process, "notifications", None)
    return (session is not None and session.disconnected) or process.recycle_marker.is_file()


class Factory:
    async def create(self, services):
        return Module(self.key, services)


class Module:
    def __init__(self, key, services, *, prepared=None, generation_root=None):
        self.key = key
        self.prepared = prepared
        self.generation_root = generation_root
        self.service_reads = {}
        self.service_exports = set()
        for operation, (caller, provider, plugin, service) in getattr(runtime, "SERVICE_READS", {}).items():
            if caller == key:
                self.service_reads[plugin, service] = provider, operation
            if provider == key:
                self.service_exports.add(operation)
        self.player_policies = getattr(runtime, "PLAYER_POLICIES", {}).get(key, ())
        self.services = services
        self.player_receipts = {}
        self.generation = None
        self.tasks = set()
        self.revision = 0
        self.io = asyncio.Lock()
        self.process = None
        self.salt = os.urandom(32)
        self.lifecycle = asyncio.Lock()
        self.binding = None
        self.recovery = None
        self.retiring = None
        self.standby = None
        self.discarding = None
        self.active_exchange = None
        self.supervisor = None

    def handlers(self):
        handlers = {}
        for operation, privacy in _plugins.capabilities(self.key).items():
            if operation in self.service_exports:
                handlers[operation] = ServiceProvider(self, operation)
                continue
            handler = NotificationCommand if operation in ("notify", "notify_group") else Command
            handlers[operation] = handler(self, operation, privacy == "owner")
        return ygl.ModuleHandlers(handlers, {}, {})

    def _arm_replacement(self, revision, process, deadline):
        loop = asyncio.get_running_loop()
        earliest = loop.time() + SLOW_EXCHANGE
        if deadline is None or deadline <= earliest:
            return None

        def prepare():
            if (
                self.revision != revision or self.generation is None
                or self.process is not process or self.standby is not None
                or (self.discarding is not None and not self.discarding.done())
            ):
                return
            # Only dependency imports run before activation. This task inherits
            # neither the caller's authority nor a copy of the chat request.
            activate = asyncio.Event()
            task = asyncio.create_task(self._boot(self.binding, activate))
            self.standby = (task, activate)

        return loop.call_at(max(earliest, deadline - PREPARE_LEAD), prepare, context=Context())

    def _discard_replacement(self):
        if self.standby is not None:
            task, _ = self.standby
            self.standby = None
            task.cancel()
            self.discarding = asyncio.gather(task, return_exceptions=True)

    async def _launch(self, binding):
        self.player_receipts.clear()
        # Recovery gets here only after the old process has been reaped.
        if self.standby is not None:
            task, activate = self.standby
            self.standby = None
            activate.set()
            try:
                return await task
            except asyncio.CancelledError:
                # Stop can arrive between the child's successful return and
                # adoption by _restore. Nobody else owns that process yet.
                if task.done() and not task.cancelled() and task.exception() is None:
                    folder, process, _ = task.result()
                    try:
                        await close_worker(process, abort=True)
                    finally:
                        await cleanup_generation(folder)
                raise
        return await self._boot(binding)

    async def _boot(self, binding, activate=None):
        # Startup callbacks can themselves request a restart. Do not expose
        # such a process as ready, or let a damaged guard cause an endless loop.
        for _ in range(9):
            result = await self._boot_once(binding, activate)
            if result is not None:
                return result
            activate = None
        raise RuntimeError("worker startup restart limit exceeded")

    async def _boot_once(self, binding, activate):
        revision = self.revision
        exe, *_, data = binding
        prefix = "run-" if self.generation_root is not None else "sayu-generation-"
        folder = tempfile.TemporaryDirectory(prefix=prefix, dir=self.generation_root)
        root = Path(folder.name)
        process = None

        async def acquire():
            # Keep ownership even if cancellation wins the race with spawn's
            # return. The caller must reap this child before deleting its files.
            nonlocal process
            options = {}
            if "notify" in _plugins.capabilities(self.key):
                options["notifications"] = lambda child: (
                    self.revision == revision and self.generation is not None
                    and self.process is child and child.returncode is None
                    and not child.recycle_marker.is_file()
                )
            process = await spawn(exe, root, data, parked=activate is not None, **options)

        try:
            await finish_cleanup(asyncio.to_thread(stage, binding, root))
            await finish_cleanup(acquire())
            if activate is not None:
                async with asyncio.timeout(60):
                    if await read_frame(process) != {"prepared": True}:
                        raise RuntimeError("worker preparation failed")
                await activate.wait()
                if self.revision != revision or self.generation is None:
                    raise ygl.ServiceUnavailable()
                process.stdin.write(b'{"activate":true}\n')
                await process.stdin.drain()
            async with asyncio.timeout(60):
                hello = await read_frame(process)
            if process.recycle_marker.is_file():
                await close_worker(process)
                process = None
                await cleanup_generation(folder)
                return None
            if hello.get("ready") is not True:
                raise RuntimeError(
                    f"worker startup failed: {hello.get('error')} ({hello.get('type')})"
                )
            salt = await asyncio.to_thread(profile_salt, data)
            return folder, process, salt
        except BaseException:
            try:
                if process is not None:
                    await close_worker(process, abort=True)
            finally:
                await cleanup_generation(folder)
            raise

    async def start(self):
        async with self.lifecycle:
            if self.generation is None:
                binding = self.prepared
                if binding is None:
                    binding = tuple(runtime.WORKERS[self.key])
                self.generation, self.process, self.salt = await self._launch(binding)
                self.binding = binding
                self.supervisor = asyncio.create_task(self._supervise(self.revision), context=Context())

    async def _supervise(self, revision):
        # A job may request recycling while the worker waits for stdin. Never
        # inject control frames into account exchanges or interrupt a delivery.
        while self.generation is not None and revision == self.revision:
            await asyncio.sleep(RECYCLE_CHECK_INTERVAL)
            process = self.process
            if (process is None or (self.recovery is not None and not self.recovery.done())
                    or not await asyncio.to_thread(_needs_replacement, process)):
                continue
            async with self.io:
                if (revision != self.revision or self.generation is None or self.process is not process):
                    continue
                self._retire_for_recycle(process)

    def _retire_for_recycle(self, process):
        self.process = None
        self.retiring = asyncio.create_task(close_worker(process), context=Context())
        self._begin_recovery()

    async def _restore(self, revision):
        if self.retiring is not None:
            retiring = self.retiring
            try:
                await asyncio.shield(retiring)
            finally:
                if retiring.done() and self.retiring is retiring:
                    self.retiring = None
        if revision != self.revision or self.generation is None:
            raise ygl.ServiceUnavailable()
        previous = self.generation
        self.generation, self.process, self.salt = await self._launch(self.binding)
        await cleanup_generation(previous)

    def _begin_recovery(self):
        if self.recovery is None or self.recovery.done():
            self.recovery = asyncio.create_task(self._restore(self.revision), context=Context())
            # Recovery may finish between commands with no waiter.
            self.recovery.add_done_callback(
                lambda task: None if task.cancelled() else task.exception()
            )
        return self.recovery

    async def _drain_tasks(self, pending):
        try:
            # The exchange may still transfer its worker to retiring.
            await finish_cleanup(asyncio.gather(*pending, return_exceptions=True))
        except asyncio.CancelledError:
            if self.retiring is not None:
                self.retiring.cancel()
                await finish_cleanup(asyncio.gather(self.retiring, return_exceptions=True))
            raise
        if self.retiring is not None:
            await self.retiring

    async def stop(self):
        async with self.lifecycle:
            generation, self.generation = self.generation, None
            self.revision += 1
            self._discard_replacement()
            pending = set(self.tasks)
            if self.supervisor is not None:
                pending.add(self.supervisor)
                self.supervisor = None
            if self.active_exchange is not None:
                pending.add(self.active_exchange)
            if self.recovery is not None:
                pending.add(self.recovery)
            for task in pending:
                task.cancel()
            if self.discarding is not None:
                pending.add(self.discarding)
                self.discarding = None
            drained = False
            try:
                await self._drain_tasks(pending)
                drained = True
            finally:
                self.player_receipts.clear()
                self.recovery = self.retiring = self.binding = None
                process, self.process = self.process, None
                try:
                    if process is not None:
                        await close_worker(process, abort=not drained)
                finally:
                    if generation is not None:
                        await cleanup_generation(generation)

    async def check_health(self):
        ready = (
            self.generation is not None
            and self.process is not None
            and self.process.returncode is None
        )
        status = ygl.HealthStatus.AVAILABLE if ready else ygl.HealthStatus.UNAVAILABLE
        return ygl.HealthReport(
            {key: ygl.CapabilityHealth(status) for key in self.handlers().capabilities}
        )

    async def exchange(
        self, request, *, revision=None, owner_context=None, invocation_context=None
    ):
        if revision is None:
            revision = self.revision
        async with self.io:
            if self.generation is None or revision != self.revision:
                raise ygl.ServiceUnavailable()
            self.active_exchange = asyncio.current_task()
            bridge = None
            try:
                if self.recovery is not None and not self.recovery.done() and self.process is not None:
                    await asyncio.shield(self.recovery)
                if (self.process is not None and self.process.returncode is None
                        and _needs_replacement(self.process)):
                    self._retire_for_recycle(self.process)
                if self.process is None or self.process.returncode is not None:
                    try:
                        await asyncio.shield(self._begin_recovery())
                    except (RuntimeError, OSError, EOFError, ValueError) as exc:
                        raise ygl.ServiceUnavailable() from exc
                    if self.generation is None or revision != self.revision:
                        raise ygl.ServiceUnavailable()
                context = owner_context if owner_context is not None else invocation_context
                bridge = await bind_invocation(self, request, owner_context, context)
                encoded = json.dumps(bridge.request, ensure_ascii=False).encode("utf-8") + b"\n"
                if len(encoded) > (MAX_REPLY if bridge.request.get("attachments") else 16384):
                    raise ValueError("worker request too large")
                process = self.process
                if revision != self.revision or process is None:
                    raise ygl.ServiceUnavailable()
                deadline = (
                    getattr(context, "deadline", None)
                    if bridge.reads or bridge.player or bridge.dialogue or bridge.service or bridge.subjects
                    or request.get("op") == "service_read" else None
                )
                if deadline is not None and deadline <= asyncio.get_running_loop().time():
                    raise TimeoutError

                async def receive():
                    return await read_frame(process)

                async def respond(answer):
                    if revision != self.revision or process is not self.process:
                        raise ygl.ServiceUnavailable()
                    process.stdin.write(json.dumps(answer).encode("ascii") + b"\n")
                    await process.stdin.drain()

                alarm = None
                try:
                    async with asyncio.timeout_at(deadline):
                        process.stdin.write(encoded)
                        alarm = self._arm_replacement(revision, process, getattr(context, "deadline", None))
                        await process.stdin.drain()
                        while True:
                            reply = await receive()
                            port = bridge.callback(reply)
                            if port is None:
                                return reply
                            if port is bridge.service:
                                await port.exchange(reply, receive, respond)
                            else:
                                await respond(await port.reply(reply))
                except BaseException:
                    # Delivery is indeterminate from the first write. This request
                    # ends here. A fresh interpreter serves subsequent commands.
                    self.process = None
                    self.retiring = asyncio.create_task(
                        close_worker(process, abort=True)
                    )
                    if self.generation is not None and revision == self.revision:
                        self._begin_recovery()
                    await asyncio.shield(self.retiring)
                    raise
                finally:
                    if alarm is not None:
                        alarm.cancel()
                    if self.process is process:
                        self._discard_replacement()
            finally:
                if bridge is not None:
                    bridge.close()
                self.active_exchange = None

    def event(self, context, private=False):
        return project_event(self.salt, context)


_plugins = PluginRegistry(runtime.PLUGINS)
_factories = _plugins.factories(Factory)
globals().update(_factories)

__all__ = [
    "Module", "Factory", "Command", "WORKERS", *_factories,
    "OwnerDialogue", "ERRORS", "UnsupportedProjection", "text_blocks",
    "MAX_REPLY", "cleanup_generation", "close_worker", "read_frame", "spawn",
    "stage", "profile_salt", "PREPARE_LEAD", "SLOW_EXCHANGE", "RECYCLE_CHECK_INTERVAL",
    "AnonymousReads", "PROFILE_MODULES", "route_for_read", "PlayerReads",
    "FORM_BINDINGS", "FORM_CAPABILITY", "PLAYER_BINDINGS",
]
