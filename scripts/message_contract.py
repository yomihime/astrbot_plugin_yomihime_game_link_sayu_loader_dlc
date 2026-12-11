"""Compare plugin message, task and trace models against the pinned runtime."""

import argparse
import asyncio
import base64
from contextvars import ContextVar
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile


def observe(types, button):
    import msgspec

    base = dict(
        bot_id="adapter",
        WS_BOT_ID="socket",
        bot_self_id="bot",
        user_id="user",
        group_id="room",
    )
    first = types.Event(**base)
    changed = types.Event(**base, raw_text="different", task_id="t2")
    direct = types.Event(**base, user_type="direct")
    first.meta_event_data["reason"] = "fixture"
    first.content.append(types.Message("text", "query"))
    encoded = msgspec.json.encode(first)
    decoded = msgspec.json.decode(encoded, type=types.Event)
    send = types.MessageSend(content=first.content, target_id="room", echo="r1")
    return {
        "fields": {
            name: list(getattr(types, name).__struct_fields__)
            for name in ("Event", "Message", "MessageReceive", "MessageSend")
        },
        "messages": [
            msgspec.to_builtins(x)
            for x in (types.Message(), types.MessageReceive(), first, send)
        ],
        "buttons": [
            msgspec.to_builtins(
                button("go", "cmd", "after", 0, 2, 1, ["role"], ["actor"])
            )
        ],
        "identity": [
            first == changed,
            first == direct,
            hash(first) == hash(changed),
            decoded == first,
            first == object(),
            type(decoded) is types.Event,
            type(decoded.content[0]) is types.Message,
            issubclass(types.Event, types.MessageReceive),
        ],
        "sessions": [first.session_id, direct.session_id, types.Event().session_id],
        "metadata": [
            first.get_meta("reason"),
            changed.get_meta("reason", "unavailable"),
            len(changed.content),
        ],
    }


def tracking_models(models):
    import importlib
    import inspect
    import pickle
    import time
    from dataclasses import asdict, is_dataclass
    from heapq import heapify, heappop
    from typing import get_args, get_type_hints, is_typeddict
    from unittest.mock import patch

    import msgspec

    def hints(model):
        return [[key, str(value)] for key, value in get_type_hints(model, include_extras=True).items()]

    contexts = (models.TraceContext, models.HttpTraceContext, models.TaskContext)
    declarations = (models.HttpTraceListItem, models.HttpTraceLogLine,
                    models.HttpTraceDetail, models.HttpTraceJsonlRecord)
    for model in (*contexts, *declarations):
        assert model.__module__ == 'gsuid_core.models'
        assert getattr(importlib.import_module(model.__module__), model.__name__) is model
    assert all(is_dataclass(model) for model in contexts)
    assert all(is_typeddict(model) for model in declarations)
    assert get_args(get_type_hints(models.TaskContext)['trace_context'])[0] is models.TraceContext
    assert get_args(get_type_hints(models.HttpTraceDetail)['logs'])[0] is models.HttpTraceLogLine
    for model in (models.HttpTraceListItem, models.HttpTraceDetail, models.HttpTraceJsonlRecord):
        assert get_type_hints(model)['status'] is models.HttpTraceLife
    assert get_args(models.HttpTraceLife) == ('running', 'completed')

    trace = models.TraceContext('task-id', 'task', 'query', 'actor', None, 'adapter', 'session', 1.5, 100.0)
    http = models.HttpTraceContext('http-id', 'http', 'GET', '/api/fixture', '127.0.0.1',
                                   None, None, 2.5, 101.0, None, 'q=redacted', None)
    http_defaults = asdict(http)
    http.response_content_type = 'application/json'
    http.response_preview = '{"ok":true}'
    assert http_defaults['response_content_type'] is http_defaults['response_preview'] is None
    assert all(type(pickle.loads(pickle.dumps(ctx))) is type(ctx) for ctx in (trace, http))

    async def plugin_handler():
        return trace

    coro = plugin_handler()
    try:
        with patch.object(time, 'perf_counter', side_effect=(10.0, 11.0, 12.0)) as clock:
            default = models.TaskContext(coro, 'default')
            first = models.TaskContext(coro, 'first', 999.0, 1, trace)
            equal_priority = models.TaskContext(coro, 'tied', priority=1)
        assert clock.call_count == 3
        assert default.trace_context is None and default.priority == 2
        assert first.trace_context is trace and first.coro is coro
        assert [default.create_time, first.create_time, equal_priority.create_time] == [10.0, 11.0, 12.0]
        assert first < default and not default < first
        assert not first < equal_priority and not equal_priority < first
        pending = [default, first]
        heapify(pending)
        assert heappop(pending) is first
        try:
            first.coro.send(None)
        except StopIteration as completed:
            assert completed.value is trace
        else:
            raise AssertionError('fixture coroutine must finish immediately')
    finally:
        coro.close()

    log = models.HttpTraceLogLine(timestamp='now', level='INFO', event='fixture', plugin='demo')
    minimal = models.HttpTraceJsonlRecord(
        trace_id=http.trace_id, method=http.method, path=http.path, query_redacted=http.query_redacted,
        client_ip=http.client_ip, user_id=http.user_id, user_name=http.user_name,
        client_request_id=http.client_request_id, content_length=http.content_length,
        start_time=http.start_ts, status='running', log_count=1,
    )
    detail = models.HttpTraceDetail(
        **minimal, duration_ms=None, error_count=0, status_code=200,
        response_content_type=http.response_content_type, response_preview=http.response_preview,
        logs=[log],
    )
    assert type(minimal) is type(detail) is dict and detail['logs'][0] is log
    assert msgspec.convert(minimal, type=models.HttpTraceJsonlRecord) == minimal
    assert msgspec.convert(detail, type=models.HttpTraceDetail) == detail
    invalid = [dict(minimal, status='invalid'), dict(minimal, duration_ms='invalid'),
               {key: value for key, value in minimal.items() if key != 'trace_id'}]
    for payload in invalid:
        try:
            msgspec.convert(payload, type=models.HttpTraceJsonlRecord)
        except msgspec.ValidationError:
            pass
        else:
            raise AssertionError('invalid HTTP trace record passed typed conversion')
    return {
        'contexts': {model.__name__: [str(inspect.signature(model)), hints(model)] for model in contexts},
        'typed_dicts': {
            model.__name__: [hints(model), model.__total__, sorted(model.__required_keys__), sorted(model.__optional_keys__)]
            for model in declarations
        },
        'trace': asdict(trace), 'http_defaults': http_defaults, 'http': asdict(http),
        'task_times': [default.create_time, first.create_time, equal_priority.create_time],
        'task_order': sorted([default, first])[0].name,
        'log': log, 'minimal_record': minimal, 'detail': detail,
    }


def node_helpers(types):
    import msgspec

    msg = types.Message
    text = msg("text", "  quoted  ")
    mixed = [text, {}, {"type": 7, "data": False}, 42, None,
             msg("text", 0), msg("text", "  "), msg("text"), msg("at", "peer")]
    media = [msg(kind, "unused") for kind in ("image", "record", "video", "file")]
    nested = [*mixed, *media]
    for _ in range(types.NODE_MAX_DEPTH + 1):
        nested = [msg("node", nested), text]
    cases = {}
    for name, data, depth in (("mixed", mixed, 0), ("nested", nested, 0),
                              ("start_at_limit", nested, types.NODE_MAX_DEPTH - 1),
                              ("tuple", tuple(mixed), 0), ("null", None, 0)):
        flattened = types.normalize_node_items(data, depth)
        cases[name] = [msgspec.to_builtins(flattened), types.format_node_preview(flattened, depth)]
    assert types.normalize_node_items([text])[0] is text
    return {
        "mark": types.NODE_MARK, "max_depth": types.NODE_MAX_DEPTH,
        "cases": cases, "before_normalization": types.format_node_preview(nested),
        "unknown_type": types.format_node_preview([msg([], "unused")]),
        "media": types.format_node_preview(media),
    }


def segments(api, button, path):
    import msgspec
    from PIL import Image

    segment = api.MessageSegment
    item = button("go", "cmd", prefix="!")
    rows = [[item], []]
    result = {
        "text": segment.text("消息"),
        "links": [
            segment.image(prefix + "fixture")
            for prefix in ("https://", "file://", "base64://")
        ],
        "images": [
            segment.image(value)
            for value in (
                b"media",
                bytearray(b"media"),
                memoryview(b"media"),
                path,
                str(path),
                Image.new("RGBA", (2, 3), (255, 0, 0, 10)),
            )
        ],
        "files": [
            segment.file(value, "名字.bin")
            for value in (path, b"media", "https://fixture.invalid/media")
        ],
        "node": segment.node(
            [
                segment.at("actor"),
                b"binary",
                "https://fixture.invalid/p",
                "base64://opaque",
                "file://cached",
                "plain",
                bytearray(b"ignored"),
            ]
        ),
        "markdown": segment.markdown("text", rows),
        "template": segment.template_markdown("example", {"key": "value"}, rows),
        "empty_buttons": [
            segment.buttons(),
            segment.buttons([]),
            segment.buttons([[]]),
        ],
        "buttons": [
            segment.template_buttons("template"),
            api.process_buttons(rows),
            item.data,
        ],
        "card": segment.card({"title": "fixture"}),
        "size": segment.image_size((2, 3)),
        "log": segment.log("WARNING", "fixture"),
        "media": [
            factory(value)
            for factory in (segment.record, segment.video)
            for value in (path, b"media", bytearray(b"media"), "file://x", "base64://x")
        ],
    }
    operand = segment()
    result["add"] = (operand + item) == [operand, item]
    return msgspec.to_builtins(result)


async def image_quality_probe(quality):
    from gsuid_core import segment
    from gsuid_core.pool import shutdown_pools
    from gsuid_core.utils.image import convert
    from gsuid_core.utils.plugins_config.gs_config import pic_gen_config
    from PIL import Image

    assert pic_gen_config.get_config("PicQuality").data == quality
    assert convert.pic_quality == segment.pic_quality == quality
    caller = ContextVar("image_conversion_caller", default="worker thread")
    caller.set("calling task")
    contexts = []
    with Image.new("RGBA", (29, 17)) as source:
        source.putdata([(i % 251, i * 71 % 251, i * 19 % 251, 80) for i in range(29 * 17)])
        original_convert = source.convert

        def observe_context(*args, **kwargs):
            contexts.append(caller.get())
            return original_convert(*args, **kwargs)

        source.convert = observe_context
        converted = []
        for value in (quality, 91):
            convert.pic_quality = value
            expected = BytesIO()
            with original_convert("RGB") as rgb:
                rgb.save(expected, format="JPEG", quality=value)
            jpeg = convert.convert_img_sync(source)
            uri = await convert.convert_img(source, is_base64=True)
            assert jpeg == expected.getvalue() and uri == "base64://" + base64.b64encode(jpeg).decode()
            converted.append(sha256(jpeg).hexdigest())
        assert converted[0] != converted[1]
        assert contexts == ["calling task", "worker thread"] * 2
        conversion_contexts = list(contexts)
        png = segment.MessageSegment.image(source)
        assert png.type == "image" and png.data.startswith("base64://")
        raw = base64.b64decode(png.data.removeprefix("base64://"), validate=True)
        with Image.open(BytesIO(raw)) as decoded, original_convert("RGB") as rgb:
            assert decoded.format == "PNG" and decoded.mode == "RGB" and decoded.tobytes() == rgb.tobytes()
        shutdown_pools()
        try:
            await convert.convert_img(source)
        except RuntimeError as exc:
            assert "shutdown" in str(exc)
        else:
            raise AssertionError("conversion started in a retired thread pool")
        return {
            "quality": quality, "jpeg": converted, "png": sha256(raw).hexdigest(),
            "contexts": conversion_contexts, "after_shutdown": "RuntimeError",
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--worker", type=Path, help="Run the Loader half from this worker archive")
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--image-quality", action="store_true", help="compare only the configured image conversion")
    parser.add_argument("--side", choices=("native", "loader"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from native_contract import ROOT, REFERENCE_COMMIT, copy_reference, offline

    if args.side:
        # Windows creates a loopback wakeup socket while constructing an event
        # loop. Create it before installing the offline audit hook for plugins.
        loop = asyncio.new_event_loop() if args.image_quality else None
        sys.addaudithook(offline)
        work = Path.cwd()
        if args.image_quality:
            from image_contract_fixture import set_image_quality
            set_image_quality(work / ("data" if args.side == "native" else "resources"), 37)
        if args.side == "native":
            sys.path.insert(0, str(work))
        else:
            sys.path.insert(0, str(args.worker or ROOT / "worker"))
            from sayu_compat import install

            install("message_fixture", "", work, source_root=work)
        if loop is not None:
            try:
                result = loop.run_until_complete(image_quality_probe(37))
            finally:
                loop.close()
            args.output.write_text(json.dumps(result), encoding="utf8")
            return
        from gsuid_core import models, segment
        from gsuid_core.message_models import Button
        result = observe(models, Button)
        assert type(segment.MessageSegment.text('fixture')) is models.Message
        path = work / "media.bin"
        path.write_bytes(b"media")
        result["segments"] = segments(segment, Button, path)
        result["node_helpers"] = node_helpers(models)
        result["tracking_models"] = tracking_models(models)
        args.output.write_text(json.dumps(result, ensure_ascii=False), encoding="utf8")
        return
    report = {"reference": REFERENCE_COMMIT}
    worker = args.worker.resolve() if args.worker else None
    if worker:
        report["worker_sha256"] = sha256(worker.read_bytes()).hexdigest()
    with tempfile.TemporaryDirectory(prefix="sayu-event-") as directory:
        for side in ("native", "loader"):
            work = Path(directory) / side
            work.mkdir()
            if side == "native":
                copy_reference(args.reference.resolve(), work)
            result = work / "result.json"
            command = [
                str(args.loader_python.resolve()) if side == "loader" else sys.executable,
                "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()),
                "--side", side, "--reference", str(work), "--output", str(result),
            ]
            if worker and side == "loader":
                command.extend(["--worker", str(worker)])
            if args.image_quality:
                command.append("--image-quality")
            subprocess.run(command, cwd=work, check=True)
            report[side] = json.loads(result.read_bytes())
    assert report["native"] == report["loader"]
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
