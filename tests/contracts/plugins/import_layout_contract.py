"""Check plugin discovery, import order, meta facades and collisions."""

import argparse
import json
import os
import sys
import tempfile
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
from types import ModuleType
from unittest import TestCase

from contracts.cli import observe_child
from contracts.support.native_contract import REFERENCE_COMMIT, ROOT, copy_reference, offline
from contracts.support.runtime_fixture import installed_runtime, select_side


def probes(script="tests/contracts/plugins/import_layout_contract.py::service_discovery"):
    return (
        (
            "server",
            script,
            (
                "GsServer.resolve_plugin_path GsServer.load_plugin GsServer.load_dir_plugins GsServer.cached_import"
            ),
        ),
    )


def stage(source, files):
    for name, body in files.items():
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf8")


def cached_import(server, entry):
    module = server.cached_import(*entry)
    assert module is server.cached_import(*entry)
    return module


def observe_facade(registry, owner):
    api_name = f"plugins.{owner}.{owner}.api"
    api = ModuleType(api_name)
    sys.modules[api_name] = api
    try:
        bound = registry.bind_meta_plugin_facade("draw", owner, [api_name])
        snapshot = registry.list_meta_plugins()
        result = [
            bound,
            snapshot.copy(),
            registry.provides_of(owner),
            registry.require("draw") is api,
            registry.import_api(owner) is api,
        ]
        snapshot.clear()
        result.append(registry.list_meta_plugins())
        registry.unregister_meta_plugin(owner)
        result.extend([registry.list_meta_plugins(), owner + ".api" in sys.modules])
        try:
            registry.require("draw")
        except registry.MetaPluginNotFoundError as exc:
            result.extend([exc.provides, str(exc)])
        else:
            raise AssertionError("retired provider still resolves")
        return result
    finally:
        sys.modules.pop(api_name, None)


def compare():
    sys.addaudithook(offline)
    root = Path.cwd()
    sys.path.insert(0, str(root))
    sys.path.insert(0, str(ROOT / "worker"))
    from gsuid_core import meta_plugins
    from gsuid_core import server as native_server
    from gsuid_core.server import GsServer
    from plugin_gss import load_entry
    from plugin_meta import install_meta
    from plugin_runtime import module_entries

    source = root / "plugins"
    source.mkdir(exist_ok=True)
    cases = {
        "Standalone": ["Standalone.py"],
        "Single": ["Single/__init__.py"],
        "Full": [
            "Full/__full__.py",
            "Full/__init__.py",
            "Full/z/__init__.py",
            "Full/a/__init__.py",
        ],
        "Nested": [
            "Nested/__nest__.py",
            "Nested/Nested/__init__.py",
            "Nested/Nested/mod/__init__.py",
        ],
        "Implicit": [
            "Implicit/Implicit/__init__.py",
            "Implicit/Implicit/sub/__init__.py",
        ],
        "NoInit": ["NoInit/__full__.py", "NoInit/sub/__init__.py"],
    }
    server = GsServer()
    result = {}
    trace = root / "import-order"
    for name, files in cases.items():
        stage(
            source,
            dict.fromkeys(files, "with open('import-order', 'a') as f: f.write(__name__ + '\\n')\n"),
        )
        target = source / (files[0] if name == "Standalone" else name)
        reference = server.load_plugin(target)
        local = module_entries(source, name)
        assert local == [(key, path) for key, path, _ in reference]
        trace.write_text("", encoding="utf8")
        for entry in reference:
            cached_import(server, entry)
        observed = trace.read_text().splitlines()
        for key, _, _ in reference:
            sys.modules.pop(key, None)
        trace.write_text("", encoding="utf8")
        for key, path in local:
            load_entry(key, path)
            load_entry(key, path)
        assert observed == trace.read_text().splitlines() == [key for key, _ in local]
        result[name] = observed
    server_port, registry = ModuleType("server"), ModuleType("meta_plugins")
    install_meta(registry, server_port, "FixtureMeta")
    fixture = source / "FixtureMeta"
    fixture.mkdir()
    observations = []
    for marker, config in (
        (False, ""),
        (True, ""),
        (False, '[tool.gsuid]\nkind = "meta"\nprovides = " draw "'),
        (True, "malformed = ["),
        (False, "malformed = ["),
    ):
        flag = fixture / "__meta_plugin__.py"
        if marker:
            flag.touch()
        else:
            flag.unlink(missing_ok=True)
        (fixture / "pyproject.toml").write_text(config, encoding="utf8")
        expected = native_server.read_meta_plugin_info(fixture)
        actual = server_port.read_meta_plugin_info(fixture)
        fields = asdict(expected) if expected else None
        assert fields == (asdict(actual) if actual else None)
        observations.append(fields)
    native_observed = observe_facade(meta_plugins, "FixtureMeta")
    assert observe_facade(registry, "FixtureMeta") == native_observed
    result["meta"] = {"discovery": observations, "facade": native_observed}
    return result


def run_layout(parser):
    parser.add_argument("--reference", type=Path)
    parser.paths("output")
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child:
        args.output.write_text(json.dumps(compare(), indent=2), encoding="utf8")
        return
    with tempfile.TemporaryDirectory(prefix="sayu-layout-") as directory:
        work = Path(directory)
        copy_reference(args.reference.resolve(), work)
        env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR", "LANG"}}
        env.update(TMP=directory, TEMP=directory, TMPDIR=directory)
        out = work / "observations.json"
        result = {
            "reference": REFERENCE_COMMIT,
            "layouts": observe_child(
                sys.executable,
                "--child",
                output=out,
                cwd=work,
                timeout=None,
                env=env,
            ),
        }
        args.output.write_text(json.dumps(result, indent=2), encoding="utf8")


async def exercise_service_discovery(side, worker):
    loader = side == "loader"
    source = select_side(side, worker) / "gsuid_core/plugins"
    name = "DiscoveryProbe"
    root = source / name
    single = root.with_suffix(".py")
    stage(
        source,
        {
            single.name: "value = 'single'",
            name + "/pyproject.toml": '[project]\ndependencies = ["discovery-probe-missing"]\n',
        },
    )
    context = nullcontext()
    if loader:
        from port_errors import Unsupported
        from service_settings import management_scope

        context = installed_runtime(
            source, name, source.parent / "data", source_root=source, runtime_mode="package"
        )

    async with context:
        from gsuid_core import server
        from gsuid_core.gss import gss

        with management_scope(writable=True) if loader else nullcontext():
            server.auto_install_dep = True
            assert gss.resolve_plugin_path(name) == single
            (entry,) = gss.load_plugin(name)
            assert entry == ("plugins." + name, single, "single")
            assert "discovery-probe-missing" not in server._pending_install
            assert gss.cached_import(*entry).value == "single"
            if loader:
                with TestCase().assertRaises(Unsupported):
                    gss.load_dir_plugins(root, "plugins")

        # A package without __full__.py still supports direct directory discovery.
        stage(
            root,
            {
                "__init__.py": "value = 'package'",
                "discovery_peer.py": "value = 'peer'",
                "child/__init__.py": "from discovery_peer import value",
            },
        )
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
                unit = cached_import(gss, item)
                values.append((unit.__name__, unit.value))
            assert [value for _, value in values] == ["package", "peer"]

    if loader:
        assert str(root) not in sys.path and "discovery_peer" not in sys.modules
        with management_scope(writable=True), TestCase().assertRaises(Unsupported):
            gss.load_dir_plugins(root, "plugins")
    return {"single": entry[0], "explicit": values}
