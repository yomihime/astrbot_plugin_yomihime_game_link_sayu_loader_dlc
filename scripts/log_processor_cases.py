"""Exercise explicit logger transforms without creating a sink or reading paths."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from io import StringIO
from unittest.mock import patch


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
