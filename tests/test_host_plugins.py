"""Exercise the public module entry point with a generated runtime."""

from importlib import import_module
import sys
from types import ModuleType
import unittest
from unittest.mock import AsyncMock, patch

from test_module_worker_recovery import MODULE, adapter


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
