"""Settings, locale and processor checks for the offline diagnostic log."""

import asyncio
import json
import sys
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from hashlib import sha256
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile


def _apply(processor, **fields):
    assert processor(None, "info", fields) is fields
    return fields


def _render_columns(log):
    render = log._build_console_renderer()
    rows = []
    for level in ("debug", "critical", "exception", "unknown-level"):
        fields = dict(timestamp="00:00", level=level, plugin="GsCore", event="probe", logger="fixture",
                      extra=[1, 2], count=3, stack="stack", exception="plain")
        rows.append((render(None, "error", fields), fields))
    return rows


def _formats(log):
    original = log.IS_DEBUG_LOG
    origins = []
    try:
        for enabled in (False, True):
            log.IS_DEBUG_LOG = enabled
            for path in ("plugins/Probe.py", "buildin_plugins/Helper/main.py", "other.py", "", None, 1):
                fields = _apply(log.add_plugin_origin_processor, pathname=path, plugin="old", event="fixture")
                assert ("pathname" in fields) == (enabled and isinstance(path, str) and bool(path))
                origins.append(fields)
    finally:
        log.IS_DEBUG_LOG = original

    inputs = (
        {}, {"event": 42}, {"event": ""}, {"event": "  "}, {"event": "[a]⟦Probe⟧ [b]⟦b⟧"},
        {"event": "[a[b]c]⟦⟧[]\n[x\ny]", "plugin": "core"},
        {"event": "🌱 preformatted", "plugin": "other"},
        {"event": "inspect", "plugin": "help"}, {"event": "ok", "plugin": "Probe"},
        {"event": "other", "plugin": 1},
    )
    emojis = [_apply(log.ensure_event_emoji_processor, **values) for values in inputs]
    for fields in emojis:
        assert _apply(log.ensure_event_emoji_processor, **fields) == fields
    return {
        "console_columns": _render_columns(log),
        "origin_processor": origins,
        "callsite": [
            _apply(log.format_callsite_processor),
            _apply(log.format_callsite_processor, pathname="plugins/Probe.py", lineno=19,
                   func_name="handle", event="[Example] text", other="preserved"),
        ],
        "brackets": [_apply(log.colorize_brackets_processor, **values) for values in inputs],
        "plugin_marks": [_apply(log.highlight_plugin_processor, **values) for values in inputs],
        "emoji_processor": emojis,
    }


def _reductions(log, Event, Message):
    messages = [
        Message("text", "a" * 499), Message("text", "b" * 500),
        {"type": "text", "data": "字" * 501}, {"type": "text", "data": None},
        {"data": {"nested": [1, 2]}},
    ]
    reduced = log.reduce_message(messages)
    assert reduced is not messages and all(a is not b for a, b in zip(reduced, messages))
    assert reduced[4]["data"]["nested"] is not messages[4]["data"]["nested"]
    assert [len(reduced[0].data), len(reduced[1].data), len(reduced[2]["data"])] == [499, 100, 100]
    event = Event(content=messages[:2], task_event=object(), file="f" * 256, image="i" * 257)
    fields = _apply(log.reduce_event_dict, event_payload=event, small="a" * 4096, large="字" * 4097)
    result = fields.pop("event_payload")
    assert result is not event and result.task_event is None and event.task_event is not None
    assert result.content[1].data == "b" * 100 and len(event.content[1].data) == 500
    assert result.file == event.file and result.image == "<257 chars omitted>" and len(event.image) == 257
    assert len(fields["small"]) == 4096 and fields["large"].startswith("字" * 256)
    console = _apply(log.format_event_for_console, event_payload=Event(content=messages[:2]),
                     messages=messages[2:], event="placeholder")
    assert "event_payload" not in console and "b" * 101 not in console["event"]
    assert len(messages[2]["data"]) == 501
    invalid = Event(command="fixture", content=None)
    fallback = _apply(log.reduce_event_dict, other=invalid)["other"]
    assert isinstance(fallback, str) and "fixture" in fallback
    return {
        "message_reduction": [reduced[0].data, reduced[1].data, *reduced[2:]],
        "event_reduction": [result.file, result.image, len(fields["small"]), fields["large"], fallback],
        "console_event": [console, _apply(log.format_event_for_console, event_payload=False, messages="unchanged")],
    }


def processor_cases(log, Event, Message):
    record = log.LogRecord("info", "fixture", "10:00")
    assert record.plugin == "SayuCore" and not hasattr(record, "__dict__")
    results = {
        "log_types": [asdict(record), list(record.__slots__), sorted(log.LogEntry.__required_keys__),
                      sorted(log.LogEntry.__optional_keys__)],
        "log_metadata": [log.IS_DEBUG_LOG, log.LEVEL_NUM_MAP],
    }
    captured = StringIO()
    error = AssertionError("explicit formatter accessed a file")
    with (redirect_stdout(captured), redirect_stderr(captured),
          patch("builtins.open", side_effect=error), patch("io.open", side_effect=error)):
        results.update(_formats(log))
        results.update(_reductions(log, Event, Message))
    assert not captured.getvalue()
    return results


def private_cases(log, Event):
    from port_errors import Unsupported

    render = log._build_console_renderer()
    captured = StringIO()
    with (redirect_stdout(captured), redirect_stderr(captured),
          patch("builtins.open", side_effect=AssertionError), patch("io.open", side_effect=AssertionError)):
        try:
            raise RuntimeError("explicit exception")
        except RuntimeError as exc:
            assert "explicit exception" not in render(None, "error", {"exc_info": True})
            text = render(None, "error", {"event": "failure", "exc_info": (type(exc), exc, exc.__traceback__)})
            assert "\nTraceback (most recent call last):\n" in text and "RuntimeError: explicit exception" in text
            assert __file__ not in text and not captured.getvalue()

    for error in (PermissionError(), Unsupported(), ExceptionGroup("fixture", [PermissionError()])):
        class FailCopy:
            def __deepcopy__(self, memo):
                raise error

        try:
            _apply(log.reduce_event_dict, value=Event(content=[FailCopy()]))
        except Exception as failure:
            assert failure is error
        else:
            raise AssertionError("reduction swallowed access denial")


def locale_cases(worker, native):
    from gsuid_core import config, i18n

    with ZipFile(worker) as archive:
        catalogs = json.loads(archive.read("plugin_locales.json"))["catalogs"]
    if native:
        assert catalogs == i18n._catalogs
    assert list(catalogs) == i18n.supported_langs()
    result = {"options": {name: option.resolve() for name, option in config.CONFIG_OPTIONS.items()}}
    for lang, catalog in catalogs.items():
        lookups = [
            (key, i18n.t(key, lang=lang), i18n.t(i18n.strip_leading_emoji(key), lang=lang))
            for key in catalog
        ]
        result[lang] = [len(lookups), sha256(json.dumps(lookups).encode()).hexdigest()]
    return result


def setting_cases():
    from gsuid_core.data_store import get_res_path
    from gsuid_core.utils.plugins_config.gs_config import StringConfig
    from gsuid_core.utils.plugins_config.models import GsFloatConfig

    class Names(list):
        pass

    class Title(str):
        pass

    class Options(dict):
        pass

    class Count(int):
        pass

    path = get_res_path("probe") / "defaults.json"
    settings = StringConfig("ConfigProbe", path, {"scale": GsFloatConfig("title", "desc", 1.5)})
    items = [
        settings.get_config("absent", value)
        for value in (Title("name"), Options(item="value"), Names(["A"]), True, 1, None)
    ]
    assert settings.set_config("scale", Count(7)) and not settings.set_config("scale", False)
    items.append(settings.get_config("scale"))
    return [(type(item).__name__, item.data) for item in items]


async def _event(stream, native):
    try:
        async with asyncio.timeout(3):
            event = await anext(stream)
    finally:
        await stream.aclose()
    header, data = event.strip().splitlines()
    payload = json.loads(data.removeprefix("data: "))
    assert payload["message_type"] == "html" and payload["timestamp"]
    if not native:
        assert payload["message"] == "[redacted]"
    return int(header.removeprefix("id: ")), payload["level"], payload["plugin"]


async def history_cases(log, native):
    assert log.LOG_HISTORY_MAX_CHARS == 8_000_000
    assert log.SSE_KEEPALIVE_SEC == 15
    marker = log.LogRecord("info", "[redacted]", "12:00", "Example")
    assert (marker.level, marker.gevent, marker.timestamp, marker.plugin) == ("info", "[redacted]", "12:00", "Example")
    entry = log.LogEntry(id=1, 时间="12:00", 日志等级="INFO", 内容=marker.gevent, 来源=marker.plugin)
    assert list(entry.values()) == [1, "12:00", "INFO", "[redacted]", "Example"]
    try:
        raise RuntimeError("test")
    except RuntimeError:
        for method in ("error", "exception", "critical"):
            assert log.auto_exc_info_processor(None, method, {})["exc_info"] == sys.exc_info()
        assert log.auto_exc_info_processor(None, "info", {}) == {}
        assert log.auto_exc_info_processor(None, "error", {"exc_info": False}) == {"exc_info": False}
    assert log.auto_exc_info_processor(None, "error", {}) == {}
    sample = log.LOG_PATH / "fixture.log"
    sample.parent.mkdir(exist_ok=True)
    sample.write_bytes(b'{}\ninvalid\n[]\n{"event": 7, "level": "error", "timestamp": 9}\n{"event":')
    assert sample in log.get_all_log_path()
    rows = log.parse_history_logs_sync(sample)
    assert len(rows) == 2
    with sample.open("ab") as out:
        out.write(b' "entry"}\n')
    latest = await log.HistoryLogData().get_parse_logs(sample)
    assert len(latest) == 3 and latest == await log.get_parse_logs(sample)

    first = log.log_seq
    entry = {"event": "fixture", "level": "debug", "timestamp": "12:00"}
    for key in entry:
        try:
            log.log_to_history(None, "debug", {k: v for k, v in entry.items() if k != key})
        except KeyError as exc:
            assert exc.args == (key,)
        else:
            raise AssertionError("accepted an incomplete log event")
    assert log.log_seq == first
    for n in range(log.LOG_HISTORY_MAXLEN + 3):
        entry = {"event": "synthetic marker", "level": "warning" if n == 5 else "debug", "timestamp": "12:00"}
        assert log.log_to_history(None, "debug", entry) is entry
    assert len(log.log_history) == log.LOG_HISTORY_MAXLEN
    assert log.log_history_chars == sum(len(row.gevent) for row in log.log_history)
    if not native:
        assert all(row.gevent == "[redacted]" for row in log.log_history)
    cases = []
    for levels, cursor in ((None, None), ([], "bad"), ([], str(log.log_seq)), (["Warning"], "0"),
                           (None, str(first + 5)), (None, str(log.log_seq - 2))):
        number, level, plugin = await _event(log.read_log(levels, cursor), native)
        cases.append((number - first, level, plugin))
    assert cases[0][0] == 3 and cases[3][:2] == (5, "WARNING")
    stream = log.read_log(last_event_id=str(log.log_seq - 1))
    replay_clock = SimpleNamespace(sleep=AsyncMock(return_value=None))
    history_module = sys.modules[log.read_log.__module__]
    with patch.object(log, "SSE_KEEPALIVE_SEC", 0), patch.object(history_module, "asyncio", replay_clock):
        assert await anext(stream) == ": keepalive\n\n"
        await stream.aclose()

    for collector in (log.trace_collector, log.http_trace_collector):
        assert not collector.get_active_traces()
    sleep = AsyncMock(side_effect=[None, asyncio.CancelledError])
    with (
        patch.object(history_module, "asyncio", SimpleNamespace(sleep=sleep)),
        patch.object(log.TraceCollector, "reclaim_stale", autospec=True,
                     side_effect=log.TraceCollector.reclaim_stale) as commands,
        patch.object(log.HttpTraceCollector, "reclaim_stale", autospec=True,
                     side_effect=log.HttpTraceCollector.reclaim_stale) as requests,
    ):
        try:
            await log.clean_trace_collector()
        except asyncio.CancelledError:
            pass
        assert commands.call_count == requests.call_count == 1
        periods = [call.args[0] for call in sleep.await_args_list]
    return {"replay": cases, "parsed": latest, "level_map": log.LEVEL_NUM_MAP, "reclaim": periods}


async def private_history_cases(log, i18n, ctx):
    import sayu_compat
    from port_errors import Unsupported

    def blocked(call):
        try:
            call()
        except Unsupported:
            return
        raise AssertionError("private file or retired reader was accessible")

    blocked(log.get_all_log_path)
    sample = log.LOG_PATH / "fixture.log"
    with ctx():
        outside = sample.parent.parent / "other.log"
        outside.write_bytes(b'{}\n')
        blocked(lambda: log.parse_history_logs_sync(outside))
        blocked(lambda: log.parse_history_logs_sync(sample.with_suffix(".json")))
        # Some Windows sandboxes do not support creating real hardlinks.
        info = SimpleNamespace(st_nlink=2, st_mode=sample.stat().st_mode)
        with patch.object(Path, "stat", return_value=info):
            blocked(lambda: log.parse_history_logs_sync(sample))
    stream = log.read_log()
    await anext(stream)
    sayu_compat.install("OtherFixture", "fixture", Path.cwd() / "other-profile")
    with ctx():
        blocked(log.get_all_log_path)
        blocked(lambda: log.parse_history_logs_sync(sample))
        blocked(i18n.load_catalogs)
    try:
        await anext(stream)
    except Unsupported:
        return
    raise AssertionError("retired stream emitted a log")
