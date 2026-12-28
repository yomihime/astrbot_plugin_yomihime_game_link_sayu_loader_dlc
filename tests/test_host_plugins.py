"""Exercise the public module entry point with a generated runtime."""

import asyncio
from importlib import import_module
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from contracts.support.runtime_fixture import MODULE, adapter


def load_plugins(definitions):
    package = ModuleType("plugin_fixture")
    package.__path__ = [str(MODULE.parent.parent)]
    package._api_v2 = adapter(()).ygl
    runtime = ModuleType("plugin_fixture.sayu.runtime")
    if definitions is not None:
        runtime.PLUGINS = definitions
    runtime.WORKERS = dict.fromkeys(definitions or (), ())
    with patch.dict(sys.modules, {package.__name__: package, runtime.__name__: runtime}):
        return import_module("plugin_fixture.sayu.module")


class HostPluginTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_manifest_capabilities_are_exposed(self):
        host = load_plugins({
            "sample": ("Plugin0Factory", {"direct": "owner"}),
            "other": ("Plugin1Factory", {"query": "owner", "lookup": "public"}),
        })
        services = object()
        sample = await host.Plugin0Factory().create(services)
        self.assertIs(sample.services, services)
        self.assertEqual(sample.key, "sample")
        handlers = sample.handlers().capabilities
        self.assertEqual(set(handlers), {"direct"})
        self.assertTrue(handlers["direct"].private)
        other = await host.Plugin1Factory().create(services)
        self.assertEqual(other.key, "other")
        handlers = other.handlers().capabilities
        self.assertEqual(set(handlers), {"query", "lookup"})
        self.assertTrue(handlers["query"].private)
        self.assertFalse(handlers["lookup"].private)

    def test_explicit_registry_never_uses_legacy_defaults(self):
        with self.assertRaisesRegex(AttributeError, "PLUGINS"):
            load_plugins(None)
        host = load_plugins({})
        self.assertFalse(hasattr(host, "StarRailFactory"))
        with self.assertRaises(KeyError):
            host.Module("starrail", None).handlers()

    def service_transport(self):
        package = ModuleType("read_fixture")
        package.__path__ = [str(MODULE.parent.parent)]
        package._api_v2 = SimpleNamespace(CapabilityReference=lambda *ref: ref)
        with patch.dict(sys.modules, {package.__name__: package}):
            return import_module("read_fixture.sayu.service_reads")

    async def test_service_completion_races_and_protocol_errors(self):
        transport = self.service_transport()
        for outcome in ("reply", "cancel", "late_cancel", "wrong_seq", "early_ack", "caller_stop"):
            with self.subTest(outcome=outcome):
                port = transport.ServiceReads(SimpleNamespace(revision=1), None)
                frame = {"invocation": port.nonce, "seq": 1}
                sent = []
                entered = asyncio.Event()
                stopped = asyncio.Event()
                marker = asyncio.get_running_loop().create_future()

                async def reply(request):
                    self.assertIs(request, frame)
                    entered.set()
                    try:
                        if outcome not in ("reply", "late_cancel"):
                            await asyncio.Event().wait()
                        return {"result": "value"}
                    finally:
                        stopped.set()

                async def receive():
                    return await marker

                async def send(answer):
                    sent.append(answer)
                    if outcome in ("reply", "late_cancel"):
                        marker.set_result(dict(frame, meta_cancelled=outcome == "late_cancel"))

                port.reply = reply
                work = asyncio.create_task(port.exchange(frame, receive, send))
                try:
                    async with asyncio.timeout(3):
                        await entered.wait()
                        if outcome == "caller_stop":
                            work.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await work
                            self.assertFalse(sent)
                        elif outcome in ("early_ack", "wrong_seq"):
                            marker.set_result(dict(frame, seq=2 if outcome == "wrong_seq" else 1,
                                                   meta_cancelled=outcome != "early_ack"))
                            with self.assertRaises(ExceptionGroup) as error:
                                await work
                            self.assertIsInstance(error.exception.exceptions[0], ValueError)
                            self.assertFalse(sent)
                        elif outcome == "cancel":
                            marker.set_result(dict(frame, meta_cancelled=True))
                            await work
                            self.assertEqual(sent, [dict(frame, error="cancelled")])
                        else:
                            await work
                            self.assertEqual(sent, [{"result": "value"}])
                        self.assertTrue(stopped.is_set())
                finally:
                    work.cancel()
                    await asyncio.gather(work, return_exceptions=True)

    async def test_dependency_stop_does_not_swallow_caller_cancellation(self):
        transport = self.service_transport()

        for cancelled in ("provider", "caller", "generation"):
            with self.subTest(cancelled=cancelled):
                entered = asyncio.Event()
                provider = asyncio.get_running_loop().create_future()

                async def invoke(parent, ref, payload):
                    self.assertEqual(ref, ("sayu_loader/notebook", "lookup"))
                    entered.set()
                    return await provider

                module = SimpleNamespace(
                    revision=1, generation=object(), key="reader",
                    service_reads={("Notebook", "lookup"): ("notebook", "lookup")},
                )
                caller = SimpleNamespace(invocation_id="request", capability_id="direct",
                                         module_id="sayu_loader/reader")
                scope = SimpleNamespace(invocation=caller, dependencies=SimpleNamespace(invoke=invoke))
                channel = transport.ServiceReads(module, scope)
                frame = dict(meta_read=["Notebook", "lookup"], invocation=channel.nonce, seq=1, payload={})
                work = asyncio.create_task(channel.reply(frame))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    if cancelled == "caller":
                        work.cancel()
                    else:
                        if cancelled == "generation":
                            module.revision += 1
                        provider.cancel()
                    if cancelled == "provider":
                        self.assertEqual(await work, dict(invocation=channel.nonce, seq=1, error="disconnected"))
                    else:
                        with self.assertRaises(asyncio.CancelledError):
                            await work
                    self.assertFalse(transport._pending)
                finally:
                    work.cancel()
                    await asyncio.gather(work, return_exceptions=True)

    async def test_start_uses_the_current_runtime_binding(self):
        host = load_plugins({"probe": ("Plugin0Factory", {"direct": "owner"})})
        module = await host.Plugin0Factory().create(None)
        host.runtime.WORKERS = {"probe": ("temporary",)}
        launch = AsyncMock(side_effect=RuntimeError("stop before spawn"))
        with patch.object(module, "_launch", launch), self.assertRaisesRegex(
            RuntimeError, "stop before spawn"
        ):
            await module.start()
        launch.assert_awaited_once_with(("temporary",))

    def test_invalid_audience_and_factory_collisions_rejected(self):
        for operation, audience in (
            ("query", "unknown"), ("direct", "public"),
            ("account", "public"), ("account_remote", "public"),
        ):
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                load_plugins({"probe": ("Plugin0Factory", {operation: audience})})
        definition = ("Plugin0Factory", {"direct": "owner"})
        with self.assertRaises(ValueError):
            load_plugins({"one": definition, "two": definition})
        with self.assertRaises(ValueError):
            load_plugins({"probe": ("Factory", {"direct": "owner"})})
