"""Compare lifecycle callbacks on single-file and package plugins in isolated interpreters."""

import argparse
import asyncio
from hashlib import sha256
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.reference import COMMIT, REFERENCE, copy_reference  # noqa: E402
from contracts.support.native_contract import ROOT, offline  # noqa: E402


def public_api():
    from gsuid_core import app_life, gss, i18n, logger, server, shutdown, web_app
    from gsuid_core.ai_core.gate import is_ai_enabled
    from gsuid_core.http_trace_middleware import HttpTraceMiddleware
    from gsuid_core.utils.plugins_config.gs_config import core_plugins_config
    from gsuid_core.web_cors_middleware import WebCorsMiddleware

    assert server.core_plugins_config is core_plugins_config
    assert server.discover_and_register_plugin_locales is i18n.discover_and_register_plugin_locales
    assert app_life.app is web_app.app and isinstance(web_app.app, app_life.FastAPI)
    assert app_life.logger is logger.logger and app_life.t is i18n.t
    assert app_life.clean_trace_collector is logger.clean_trace_collector
    assert app_life.HttpTraceMiddleware is HttpTraceMiddleware
    assert app_life.WebCorsMiddleware is WebCorsMiddleware and app_life.is_ai_enabled is is_ai_enabled
    assert app_life.shutdown_event is shutdown.shutdown_event
    api = {"on_bot_connect": str(inspect.signature(gss.gss.on_bot_connect))}
    for phase in ("start_before", "start", "shutdown"):
        for key in ("on_core_" + phase, "core_" + phase + "_execute"):
            method = getattr(server, key)
            assert method.__module__ == server.__name__ and method.__qualname__ == key
            api[key] = str(inspect.signature(method))
            if key.endswith("_execute"):
                assert getattr(app_life, key) is method
    app = app_life.app
    api["docs"] = [app.docs_url, app.redoc_url, app.openapi_url]
    return api


async def exercise(side, worker):
    sys.addaudithook(offline)
    loader = side == "loader"
    sys.path.insert(0, str(worker if loader else Path.cwd()))
    old = None
    cases = {}
    for kind in (("single", "package") if loader else (side,)):
        os.environ["GSUID_ENABLE_OPENAPI"] = "YeS" if kind == "package" else "0"
        base = Path.cwd() / (kind if loader else "gsuid_core")
        source = base / "plugins"
        name = "HookProbe"
        entry = source / (name + ".py" if kind == "single" else name + "/__init__.py")
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_bytes((ROOT / "tests/lifecycle_hook_fixture.py").read_bytes())
        if loader:
            import sayu_compat
            from plugin_runtime import PluginRuntime
            from port_errors import Unsupported
            from service_settings import management_scope

            data = base / "data"
            sayu_compat.install(name, "", data, source_root=source)
            runtime = PluginRuntime(data)
            with management_scope(writable=True):
                await runtime.start(source, name)
            assert runtime.hook_errors == {"start": "ValueError"}
        from gsuid_core import app_life, server, shutdown
        from gsuid_core.gss import gss

        if not loader:
            (declaration,) = gss.load_plugin(name)
            gss.cached_import(*declaration)
            await server.core_start_before_execute()
            await server.core_start_execute()
        unit = sys.modules["plugins." + name]
        assert unit.started.is_set() and not unit.task.done()
        assert gss.bot_connect_def == {unit.connected}
        api = public_api()
        assert api["docs"] == (["/docs", "/redoc", "/openapi.json"] if kind == "package" else [None] * 3)
        if old is not None:
            assert old.shutdown_event is not shutdown.shutdown_event and old.shutdown_event.is_set()
            with management_scope(writable=True):
                for register in (old.gss.on_bot_connect, old.on_core_start, old.on_core_shutdown):
                    try:
                        register(old.connected)
                    except Unsupported:
                        continue
                    raise AssertionError("retired decorator registered a callback")
            assert gss.bot_connect_def == {unit.connected} and not old.gss.bot_connect_def
        if loader:
            await runtime.stop()
            assert unit.task.cancelled() and app_life.retired
            assert "plugins." + name not in sys.modules
            old = unit
        else:
            shutdown.shutdown_event.set()
            await server.core_shutdown_execute()
            # The native process ends after shutdown. An in-process worker
            # must drain this peer before returning control to its next owner.
            unit.task.cancel()
            await asyncio.gather(unit.task, return_exceptions=True)
        assert unit.events == [["sync", True], ["async", True], ["failure", False],
                               ["shutdown", True], ["retired", True]]
        cases[kind] = {"api": api, "events": unit.events}
    return cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--worker-sha256", required=True)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--side", choices=("loader", "single", "package"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    worker = args.worker.resolve()
    assert sha256(worker.read_bytes()).hexdigest() == args.worker_sha256
    if args.side:
        report = asyncio.run(exercise(args.side, worker))
    else:
        report = {"reference": COMMIT, "worker_sha256": args.worker_sha256, "native": {}, "loader": {}}
        with TemporaryDirectory(prefix="sayu-hooks-") as tmp:
            for side in ("single", "package", "loader"):
                work = Path(tmp) / side
                work.mkdir()
                if side != "loader":
                    report.update(copy_reference(REFERENCE, work))
                exe = args.loader_python.resolve() if side == "loader" else sys.executable
                output = work / "observed.json"
                subprocess.run([exe, "-IB", "-X", "utf8", __file__, "--worker", worker,
                                "--worker-sha256", args.worker_sha256, "--output", output, "--side", side],
                               cwd=work, check=True, timeout=90)
                report["loader" if side == "loader" else "native"].update(json.loads(output.read_bytes()))
        assert report["native"] == report["loader"]
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
