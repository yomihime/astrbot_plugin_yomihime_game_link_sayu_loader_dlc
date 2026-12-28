"""Offline parity probes for private Core settings and severity-only worker diagnostics."""

import argparse
import asyncio
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import ModuleType

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts.support.reference import COMMIT, REFERENCE, copy_reference  # noqa: E402
from contracts.config.config_log_checks import history_cases, locale_cases, private_history_cases, setting_cases  # noqa: E402
from contracts.config.log_processor_cases import private_cases, processor_cases  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402


async def exception_probe(log):
    @log.handle_exceptions
    async def sample(value, *, fail=False):
        if fail:
            raise RuntimeError("synthetic failure")
        return value

    return [
        sample.__name__,
        sample.__wrapped__.__name__,
        await sample("ok"),
        await sample("unused", fail=True),
    ]


async def check_private_errors(log, diag):
    from port_errors import Unsupported
    from target_transport import UnsupportedMessage

    class PrivateError(Exception):
        def __str__(self):
            raise AssertionError("formatted private exception")

    @log.handle_exceptions
    async def fail(error):
        raise error

    def files():
        return {p: p.stat().st_mtime_ns for p in Path.cwd().rglob("*") if p.is_file()}

    sample = "private-fixture-marker"
    captured = StringIO()
    original = files()
    before = diag.counts["ERROR"]
    with redirect_stdout(captured), redirect_stderr(captured):
        log.logger.bind(plugin=sample).warning(sample, details=sample)
        assert await fail(PrivateError(sample)) is None
        for error in (
            PermissionError(sample),
            Unsupported(sample),
            UnsupportedMessage(sample),
            ExceptionGroup(sample, [PermissionError(sample)]),
            asyncio.CancelledError(),
        ):
            try:
                await fail(error)
            except BaseException as observed:
                assert observed is error
            else:
                raise AssertionError(
                    "authorization failure or cancellation was swallowed"
                )
    assert diag.counts["ERROR"] == before + 1 and not captured.getvalue()
    assert sample not in repr(vars(diag)) and files() == original


async def bound_cases(log, *, native):
    import logging

    calls = []

    class Observe(logging.Handler):
        def emit(self, record):
            if not native:
                assert record.msg == "[redacted]" and not record.args
                assert not record.exc_info and not hasattr(record, "private")
            calls.append(record.levelno)

    sink = Observe()
    root = log.logger
    bound = root.bind(slot=1).try_unbind("absent", "slot", "slot").bind(probe=2)
    assert isinstance(bound, log.TraceCapableBoundLogger)
    try:
        bound.unbind("slot")
    except KeyError:
        pass
    else:
        raise AssertionError("try_unbind kept a removed key")
    state = [bound.name, bound.level, bound.disabled, bound.propagate,
             bound.hasHandlers(), bound.getChild("probe").name]
    level = bound.level
    assert bound.getEffectiveLevel() == bound.get_effective_level() == 5
    bound.addHandler(sink)
    try:
        assert sink in root.handlers
        bound.setLevel("WARNING")
        assert root.level == 30 and not bound.isEnabledFor(20) and bound.is_enabled_for(30)
        bound.info("filtered")
        await bound.adebug("filtered")
        bound.setLevel("TRACE")
        assert bound.trace("test") is None and bound.success("test") is None
        assert bound.fatal("test") is None and bound.log(30, "test") is None
        for name in ("adebug", "ainfo", "awarning", "aerror", "acritical", "afatal"):
            assert await getattr(bound, name)("test") is None
        try:
            raise ValueError("fixture")
        except ValueError:
            assert await bound.aexception("test") is None
        assert await bound.alog(20, "test") is None
        record = bound.makeRecord(bound.name, 20, "fixture.py", 3, "test", (), None, extra={"private": 7})
        bound.handle(record)
        bound.callHandlers(record)
        assert calls == [5, 25, 50, 30, 10, 20, 30, 40, 50, 50, 40, 20, 20, 20]
        for name in ("trace", "success", "ainfo", "alog"):
            try:
                getattr(bound, name)()
            except TypeError:
                pass
            else:
                raise AssertionError("missing event was accepted")
        if not native:
            class Sensitive:
                def __str__(self):
                    raise AssertionError("formatted a private input")

            private = Sensitive()
            await bound.bind(value=private).ainfo(private, private, extra=private)
            assert len(calls) == 15
            calls.pop()
    finally:
        bound.removeHandler(sink)
        bound.setLevel(level)
        sink.close()
    assert sink not in bound.handlers
    # Explicit construction with a plugin-owned stdlib logger and processors.
    events = []
    isolated = logging.Logger("probe", 5)
    isolated.propagate = False
    isolated.addHandler(logging.NullHandler())

    def capture(logger, method, fields):
        events.append((method, fields["event"], fields["category"]))
        return fields["event"]

    manual = log.TraceCapableBoundLogger(isolated, [capture], {"category": "manual"})
    manual.trace("a")
    manual.success("b")
    manual.info("c")
    assert events == [("trace", "a", "manual"), ("success", "b", "manual"), ("info", "c", "manual")]
    return dict(state=state, levels=calls, processors=events)


async def observe(mode, worker):
    sys.addaudithook(offline)
    work = Path.cwd()
    if mode == "native":
        sys.path.insert(0, str(work))
        from gsuid_core.config import CONFIG_DEFAULT, CoreConfig, core_config
        from gsuid_core import logger as log
        from gsuid_core.logger import logger, log_history
        from gsuid_core.models import Event, Message

        rebuild, ctx = CoreConfig, nullcontext
    else:
        sys.path.insert(0, str(worker))
        import sayu_compat
        from plugin_core_config import install_core_config
        from plugin_messages import Event, Message
        from port_errors import Unsupported
        from service_settings import management_scope

        sayu_compat.install("LogFixture", "fixture", work / "data", source_root=work)
        from gsuid_core import config as module, logger as log

        core_config = module.core_config
        rebuild = module.CoreConfig
        CONFIG_DEFAULT = module.CONFIG_DEFAULT
        logger = log.logger
        diag = logger._diagnostics

        def ctx():
            return management_scope(writable=True)

    keys = (
        "HOST",
        "PORT",
        "LANGUAGE",
        "masters",
        "superusers",
        "command_start",
        "log",
        "misfire_grace_time",
        "enable_empty_start",
    )
    results = {
        "defaults": {k: [CONFIG_DEFAULT[k], core_config.get_config(k)] for k in keys}
    }
    from gsuid_core import config, data_store, i18n

    assert config.CONFIG_PATH == data_store.get_res_path() / "config.json"
    assert config.OLD_CONFIG_PATH.parent == data_store.core_path
    assert config.OLD_CONFIG_PATH.name == config.CONFIG_PATH.name
    assert config.CONFIG_PATH.is_file()
    assert log.error_mark_path is data_store.error_mark_path and log.get_res_path is data_store.get_res_path
    assert log.LOG_MODULE_EMOJI is i18n.LOG_MODULE_EMOJI
    assert log.t is i18n.t and log.starts_with_emoji is i18n.starts_with_emoji
    results["paths"] = [p.relative_to(data_store.get_res_path()).as_posix()
                        for p in (log.LOG_PATH, log.error_mark_path)]
    results["module_emoji"] = dict(i18n.LOG_MODULE_EMOJI)
    results["catalogs"] = locale_cases(worker, mode == "native")
    i18n.LOG_MODULE_EMOJI["sample_fixture"] = "🎯"
    try:
        i18n.load_catalogs()
        results["custom_emoji"] = [
            log.emoji_for_origin("sample-fixture"),
            i18n.emoji_for_log_key("log.sample_fixture.event"),
            log.ensure_event_emoji_processor(None, "info", {"event": "sample", "plugin": "sample-fixture"}),
        ]
    finally:
        del i18n.LOG_MODULE_EMOJI["sample_fixture"]
    with ctx():
        results["unknown"] = [
            core_config.get_config("absent"),
            core_config.set_config("absent", True),
        ]
        results["language"] = [
            core_config.set_config("LANGUAGE", "en"),
            rebuild().get_config("LANGUAGE"),
        ]
        core_config.lazy_set_config("LANGUAGE", "ja")
        results["lazy"] = [
            core_config.get_config("LANGUAGE"),
            rebuild().get_config("LANGUAGE"),
        ]
        core_config.lazy_write_config()
        results["lazy"].append(rebuild().get_config("LANGUAGE"))
        core_config.lazy_set_config("command_start", ["!", "!!"])
        core_config.lazy_set_config("enable_empty_start", False)
        results["prefix"] = [rebuild().get_config("command_start")]
        core_config.lazy_write_config()
        restored = rebuild()
        results["prefix"].extend(
            [
                restored.get_config("command_start"),
                restored.get_config("enable_empty_start"),
            ]
        )
        saved = {"framework_aliases": ["Fixture", "Test"], "misfire_grace_time": 135}
        for key, value in saved.items():
            assert core_config.set_config(key, value)
        on_disk = json.loads(config.CONFIG_PATH.read_bytes())
        other = rebuild()
        results["profile_file"] = {key: other.get_config(key) for key in (*saved, "command_start")}
        assert all(on_disk[key] == value for key, value in results["profile_file"].items())
        assert other.get_config("misfire_grace_time") == 135
        if mode == "loader":
            assert not ({"REGISTER_CODE", "WS_TOKEN", "TRUSTED_IPS"} & on_disk.keys())
            from plugin_scheduler import GenerationScheduler

            scheduler = GenerationScheduler()
            assert scheduler._apply_profile(other)["misfire_grace_time"] == 135
    if mode == "native":
        log_history.clear()
        log.log_history_chars = 0
    bound = logger.bind(category="fixture")
    labels = ("", " GsCore ", "CORE", "help", "global-val", "svc名", "X" * 20)
    results["labels"] = [
        [
            log.hl_plugin(label),
            log.strip_plugin_marks("a⟦⟧" + log.hl_plugin(label) + "⟦b⟧"),
            log.emoji_for_origin(label),
            log.format_origin_badge(label),
            *[
                log.format_plugin_name_badge(label, pad_width=n)
                for n in (None, 0, 1, 5)
            ],
        ]
        for label in labels
    ]
    results["origins"] = [
        log.resolve_plugin_from_pathname(s)
        for s in (
            "plugins/Fixture/commands.py",
            "gsuid_core/plugins/Probe.py",
            "root/buildin_plugins/helpers.py",
            "plugins/__pycache__/x.pyc",
            "src/plugins",
            "unknown.py",
            "plugins/outer/plugins/inner",
            "",
        )
    ]
    before = len(log_history) if mode == "native" else len(diag.recent)
    results.update(processor_cases(log, Event, Message))
    assert (len(log_history) if mode == "native" else len(diag.recent)) == before
    results["bound"] = [
        isinstance(bound, log.TraceCapableBoundLogger),
        isinstance(bound.unbind("category"), log.TraceCapableBoundLogger),
        sorted(k for k in vars(log.TraceCapableLogger) if not k.startswith("_")),
    ]
    results["decorated"] = await exception_probe(log)
    accepted = []
    for severity in (
        "trace",
        "debug",
        "info",
        "success",
        "warning",
        "error",
        "critical",
        "exception",
    ):
        accepted.append(getattr(bound, severity)("synthetic event") is None)
    results["logged"] = accepted
    results["opt_present"] = hasattr(logger, "opt")
    for label, op in (
        ("unbind", lambda: bound.unbind("missing")),
        ("new_unbind", lambda: bound.new(other="value").unbind("other")),
    ):
        try:
            op()
        except Exception as e:
            results[label] = type(e).__name__
        else:
            results[label] = "ok"
    results["levels"] = (
        [r.level.upper() for r in log_history]
        if mode == "native"
        else [level for level, _ in diag.recent]
    )
    for label, emit in (
        ("no_event", lambda: logger.debug()),
        ("null_event", lambda: logger.debug(None)),
        ("bound_event", lambda: logger.bind(event="fixture").debug(None)),
        ("bound_null_event", lambda: logger.bind(event=None).debug()),
    ):
        try:
            results[label] = emit()
        except KeyError as exc:
            results[label] = [type(exc).__name__, exc.args]
    if mode == "loader":
        private_cases(log, Event)
        await check_private_errors(log, diag)
        for key in ("masters", "superusers", "WS_TOKEN", "REGISTER_CODE"):
            with ctx():
                try:
                    core_config.set_config(key, "fixture")
                except Unsupported:
                    pass
                else:
                    raise AssertionError("host authority can be overwritten")
        try:
            core_config.set_config("LANGUAGE", "en")
        except Unsupported:
            pass
        else:
            raise AssertionError("ungranted profile write")
        copy = core_config.get_config("masters")
        copy.append("fixture")
        assert not core_config.get_config("masters")
        other = install_core_config(ModuleType("other"), work / "other")
        assert other.get_config("LANGUAGE") == "zh-cn"
        marker = "sensitive-test-value"
        for _ in range(100):
            logger.error(marker, metadata=marker, exc_info=RuntimeError(marker))
        assert len(diag.recent) == 64 and diag.counts["ERROR"] >= 100
        assert marker not in repr(diag.recent) and marker not in repr(diag.counts)
    with ctx():
        results["typed_defaults"] = setting_cases()
        results["history"] = await history_cases(log, mode == "native")
    if mode == "loader":
        await private_history_cases(log, i18n, ctx)
    results["logger_methods"] = await bound_cases(log, native=mode == "native")
    return results


def main():
    import hashlib

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("native", "loader"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--reference", type=Path, default=REFERENCE
    )
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    args = parser.parse_args()
    if hashlib.sha256(args.worker.read_bytes()).hexdigest() != args.sha256:
        parser.error("worker digest mismatch")
    if args.mode:
        result = asyncio.run(observe(args.mode, args.worker))
    else:
        result = {"reference": COMMIT, "worker_sha256": args.sha256}
        with tempfile.TemporaryDirectory(prefix="sayu-config-log-") as tmp:
            for mode in ("loader", "native"):
                work = Path(tmp) / mode
                work.mkdir()
                if mode == "native":
                    copy_reference(args.reference.resolve(), work)
                output = work / "observed.json"
                subprocess.run(
                    [
                        sys.executable if mode == "native" else str(args.loader_python.resolve()),
                        "-IB",
                        "-X",
                        "utf8",
                        __file__,
                        "--mode",
                        mode,
                        "--worker",
                        str(args.worker.resolve()),
                        "--sha256",
                        args.sha256,
                        "--output",
                        str(output),
                    ],
                    cwd=work,
                    env={**os.environ, "HOME": str(work), "USERPROFILE": str(work)},
                    check=True,
                    timeout=60,
                )
                result[mode] = json.loads(output.read_bytes())
        if result["loader"] != result["native"]:
            raise AssertionError(result)
    args.output.write_text(
        json.dumps(result, ensure_ascii=True) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
