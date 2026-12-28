"""Compare same-name entry selection and explicit subpackage imports."""

from contextlib import nullcontext
from pathlib import Path
import sys
from unittest import TestCase

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


def probes(script="tests/contracts/services/service_discovery_contract.py"):
    return (("server", script, (
        "GsServer.resolve_plugin_path GsServer.load_plugin GsServer.load_dir_plugins GsServer.cached_import"
    )),)


async def exercise(side, worker):
    sys.addaudithook(offline)
    loader = side == "loader"
    sys.path.insert(0, str(worker if loader else Path.cwd()))
    source = Path.cwd() / "gsuid_core/plugins"
    name = "DiscoveryProbe"
    root = source / name
    root.mkdir(parents=True)
    single = root.with_suffix(".py")
    single.write_text("value = 'single'", encoding="utf8")
    (root / "pyproject.toml").write_text(
        '[project]\ndependencies = ["discovery-probe-missing"]\n', encoding="utf8"
    )
    if loader:
        import sayu_compat
        from plugin_runtime import PluginRuntime
        from port_errors import Unsupported
        from service_settings import management_scope

        data = source.parent / "data"
        sayu_compat.install(name, "", data, source_root=source, runtime_mode="package")
        runtime = PluginRuntime(data)
        runtime.install(source, name)
    from gsuid_core import server
    from gsuid_core.gss import gss

    try:
        with management_scope(writable=True) if loader else nullcontext():
            server.auto_install_dep = True
            assert gss.resolve_plugin_path(name) == single
            entry, = gss.load_plugin(name)
            assert entry == ("plugins." + name, single, "single")
            assert "discovery-probe-missing" not in server._pending_install
            assert gss.cached_import(*entry).value == "single"
            if loader:
                with TestCase().assertRaises(Unsupported):
                    gss.load_dir_plugins(root, "plugins")

        # A package without __full__.py still supports direct directory discovery.
        (root / "__init__.py").write_text("value = 'package'", encoding="utf8")
        (root / "discovery_peer.py").write_text("value = 'peer'", encoding="utf8")
        child = root / "child"
        child.mkdir()
        (child / "__init__.py").write_text("from discovery_peer import value", encoding="utf8")
        assert gss.resolve_plugin_path(name) == root
        assert gss.resolve_plugin_path(single.name) == single
        if loader:
            with management_scope(service_read=True), TestCase().assertRaises(Unsupported):
                gss.load_dir_plugins(root, "plugins")
            assert str(root) not in sys.path
        with management_scope(writable=True) if loader else nullcontext():
            entries = gss.load_dir_plugins(root, "plugins")
            assert entries == gss.load_dir_plugins(root, "plugins")
            assert sys.path.count(str(root)) == 1
            if loader:
                with TestCase().assertRaises(Unsupported):
                    gss.load_dir_plugins(source.parent, "plugins")
                with TestCase().assertRaises(Unsupported):
                    gss.cached_import(entries[1][0], entries[0][1], "module")
            values = []
            for item in entries:
                unit = gss.cached_import(*item)
                assert unit is gss.cached_import(*item)
                values.append((unit.__name__, unit.value))
            assert [value for _, value in values] == ["package", "peer"]
            return {"single": entry[0], "explicit": values}
    finally:
        if loader:
            await runtime.stop()
            assert str(root) not in sys.path and "discovery_peer" not in sys.modules
            with management_scope(writable=True), TestCase().assertRaises(Unsupported):
                gss.load_dir_plugins(root, "plugins")


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
