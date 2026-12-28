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
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

IMAGE_URL = "https://fixture.invalid/approved.png"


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

    trace = models.TraceContext('task-id', 'task', 'query', 'actor', None, 'adapter', 'session', 'fixture', 1.5, 100.0)
    assert trace.plugin == 'fixture'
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
    try:
        types.format_node_preview([msg([], "unused")])
    except TypeError as exc:
        unknown = type(exc).__name__
    else:
        raise AssertionError("unhashable segment type accepted")
    return {
        "mark": types.NODE_MARK, "max_depth": types.NODE_MAX_DEPTH,
        "cases": cases, "before_normalization": types.format_node_preview(nested),
        "unknown_type": unknown,
        "media": types.format_node_preview(media),
        "limit": types.NODE_MAX_MEDIA,
        "media_preview": types.format_node_preview(media, media_ids={1: "aud_example", 2: "vid_example"}),
    }


def segments(api, button, path):
    from inspect import signature
    from typing import get_args, get_origin
    import msgspec
    from PIL import Image

    segment = api.MessageSegment

    def annotation(value):
        origin = get_origin(value)
        if origin:
            return [origin.__name__, *map(annotation, get_args(value))]
        return getattr(value, "__name__", repr(value))

    def public_signature(function):
        sig = signature(function)
        return [[p.name, annotation(p.annotation)] for p in sig.parameters.values()] + [
            ["return", annotation(sig.return_annotation)]
        ]

    item = button("go", "cmd", prefix="!")
    rows = [[item], []]
    result = {
        "signatures": {
            name: public_signature(getattr(obj, name))
            for obj, names in (
                (
                    segment,
                    (
                        "image",
                        "text",
                        "buttons",
                        "template_buttons",
                        "markdown",
                        "template_markdown",
                        "card",
                        "image_size",
                        "at",
                        "node",
                        "record",
                        "file",
                        "video",
                        "log",
                    ),
                ),
                (
                    api,
                    (
                        "process_buttons",
                        "convert_message",
                        "to_markdown",
                        "markdown_to_template_markdown",
                        "check_same_buttons",
                    ),
                ),
            )
            for name in names
        },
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


def write_templates(root):
    rows = {"rows": [{"buttons": [{
        "render_data": {"label": "Go", "visited_label": "Done"},
        "action": {"data": "/go"},
    }]}]}
    for filename, value in (
        ("buttons/example.json", json.dumps(rows)),
        ("custom_buttons/id.json", '{"id":"button-set"}'),
        ("custom_buttons/custom.json", '{"custom_button":[["Go"]]}'),
        ("markdown/default.md", "Card {{.title}}"),
        ("markdown/detailed.md", "Card {{.title}} / {{.body}}"),
        ("markdown/local_card_alt.md", "Card {{.local}}"),
    ):
        path = root / "template" / filename
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(value, "utf8")


async def linked_image_probe(loader):
    from gsuid_core import segment

    calls = []
    body = b"\x89PNG\r\n\x1a\nfixture"

    async def fixture_get(url):
        calls.append(url)
        return SimpleNamespace(content=body)

    def public_read(url, limit, **kwargs):
        calls.append(url)
        return 200, {"Content-Type": "image/png"}, body

    make = segment.MessageSegment
    original = make.image(IMAGE_URL)
    stub = (
        patch("plugin_public_http.read_public_https", public_read)
        if loader
        else patch.object(segment, "sget", fixture_get)
    )
    with stub:
        (first,) = await segment.convert_message(original, "onebot", "static")
        (second,) = await segment.convert_message(
            make.node([original]), "onebot", "static"
        )
        assert second.data == [first] and calls == [IMAGE_URL]
        assert segment.URL_MAP[IMAGE_URL] == first.data
        segment.URL_MAP.clear()
        assert await segment.convert_message(original, "onebot", "static") == [first]
        assert calls == [IMAGE_URL, IMAGE_URL]
        if loader:
            from port_errors import Unsupported

            unapproved = "https://fixture.invalid/unpublished.png"
            segment.URL_MAP[unapproved] = first.data
            try:
                await segment.convert_message(
                    make.image(unapproved), "onebot", "static"
                )
            except Unsupported:
                pass
            else:
                raise AssertionError(
                    "a cache entry granted access to an undeclared URL"
                )
            del segment.URL_MAP[unapproved]
            assert calls == [IMAGE_URL, IMAGE_URL]
    results = {
        "settings": [
            segment.pic_srv,
            segment.SERVER,
            segment.IS_UPLOAD,
            segment.pclient is None,
        ],
        "cache": dict(segment.URL_MAP),
        "calls": calls,
        "link": await segment._image_to_local_url(original.data),
        "inline": await segment._image_to_url(first.data, "link", first),
    }
    loose = "base64://Y WJj"
    with patch.object(segment, "IS_UPLOAD", True):
        results["canonical"] = [make.image(loose), make.node([loose])]
        assert results["canonical"][0].data == "base64://YWJj"
    if loader:
        for operation in (
            segment._image_to_local_url(body),
            segment._image_to_remote_url(body),
            segment._image_to_url(body, "link_local", first),
            segment._image_to_url(body, "link_remote", first),
        ):
            try:
                await operation
            except Unsupported:
                continue
            raise AssertionError("ungranted image publication")
    return results


async def conversion_probe(*, loader):
    import msgspec
    from gsuid_core import global_val, load_template, segment
    from gsuid_core.message_models import Button
    from gsuid_core.models import Message

    make = segment.MessageSegment
    inline = "base64://YWJj"
    link = make.image("https://fixture.invalid/image")
    node = make.node([make.text("before"), Message("image", b"bytes"), make.at("actor")])
    results = {}
    for name, value in (
        ("plain", "hello"),
        ("url_text", "https://fixture.invalid"),
        ("empty", []),
        ("strings", ["hello", "file://adapter", inline]),
        ("mixed", ["hello", inline, b"data", bytearray(b"buf"), memoryview(b"view"), node, "file://adapter"]),
        ("empty_image", Message("image")),
    ):
        results[name] = await segment.convert_message(value, "onebot", "first")
    results["linked"] = await segment.convert_message(link, "qqgroup", "second")
    # 0.12.6 treats base64:// as an opaque adapter frame in this conversion
    # mode. The delivery boundary independently rejects malformed image data.
    results["invalid_input"] = await segment.convert_message("base64://A", "onebot", "first")
    assert results["invalid_input"] == [Message("image", "base64://A")]
    try:
        await segment.convert_message(Message("image", "invalid"), "onebot", "first")
    except TypeError as error:
        results["unknown_image"] = str(error)
    else:
        raise AssertionError("unknown image type accepted")
    assert results["unknown_image"] == "不支持的图片数据类型: str"
    try:
        global_val.merge_dict({"group": {"a": 3}}, {"group": {"a": 4, "b": 1}})
    except KeyError as exc:
        results["incomplete_counts"] = [type(exc).__name__, *exc.args]
    else:
        raise AssertionError("incomplete platform counters accepted")
    left = dict(global_val.platform_val, command=3, group={"room": {"a": 3}}, user={"actor": {"a": 1}})
    right = dict(global_val.platform_val, command=5, group={"room": {"a": 4, "b": 1}}, user={"actor": {"b": 5}})
    merged = global_val.merge_dict(left, right)
    assert merged["command"] == 8 and merged["group"] == {"room": {"a": 7, "b": 1}}
    assert merged["user"] == {"actor": {"a": 1, "b": 5}}
    assert left["group"]["room"] == {"a": 3} and right["user"]["actor"] == {"b": 5}
    results["traffic"] = [
        await global_val.get_global_val("onebot", "first"),
        await global_val.get_global_val("qqgroup", "second"),
        global_val.get_platform_val(None, None),
        merged,
    ]
    assert [entry["image"] for entry in results["traffic"][:3]] == [8, 1, 9]
    results["static_image"] = await linked_image_probe(loader)
    results["custom"] = load_template.custom_buttons
    results["templates"] = load_template.markdown_templates
    results["scoped"] = load_template.markdown_templates_by_bot
    buttons = load_template.parse_button(load_template.button_templates["example"])
    assert buttons == [Button("Go", "/go", "Done")]
    other = Button("Next", "/next")
    results["same"] = [
        await segment.check_same_buttons(a, b)
        for a, b in ((buttons, []), (buttons, [other]), (buttons + [other], [other] + buttons),
                     (buttons * 2, buttons + [other]))
    ]
    assert results["same"] == [False, False, True, True]
    text = make.text("line\nnext")
    data = [text, link, make.image_size((10, 20)), make.image("file://adapter"), make.at("actor")]
    assert await segment.to_markdown(data) is data
    results["markdown"] = await segment.to_markdown(data, buttons)
    results["early_size"] = await segment.to_markdown([make.image_size([5, 6]), link], [])
    results["multiple"] = await segment.to_markdown(
        [link, make.image_size((3, 4)), link, make.image_size((7, 8))], []
    )
    assert "#7px #8px" in results["multiple"][-1].data
    for key in (None, "local", "unknown"):
        source = [*make.markdown("Card title / first\nsecond"), text, *make.markdown("unmatched")]
        results[f"match_{key}"] = await segment.markdown_to_template_markdown(source, key)
    assert results["match_None"][0].data["template_id"] == "detailed"
    assert results["match_local"][0].data["template_id"] == "card_alt"
    assert results["match_unknown"][0].type == "markdown"
    segment.is_lf = False
    segment.force_send_md = True
    segment.is_split_button = True
    results["split"] = await segment.to_markdown([text], buttons)
    results["forced"] = await segment.to_markdown([text])
    if loader:
        from port_errors import Unsupported

        segment.IS_UPLOAD = True
        for operation in (
            lambda: global_val.get_global_val("onebot", "first", day=1),
            lambda: global_val.get_global_val(None, None),
            lambda: segment.to_markdown([make.image(b"private")], buttons),
        ):
            try:
                await operation()
            except Unsupported:
                continue
            raise AssertionError("operation requires a host capability")
        segment.IS_UPLOAD = False
    return msgspec.to_builtins(results)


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
    event_loop_thread = get_ident()
    on_loop = []
    with Image.new("RGBA", (29, 17)) as source:
        source.putdata([(i % 251, i * 71 % 251, i * 19 % 251, 80) for i in range(29 * 17)])
        original_convert = source.convert

        def observe_context(*args, **kwargs):
            contexts.append(caller.get())
            on_loop.append(get_ident() == event_loop_thread)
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
        assert contexts == ["calling task"] * 4
        assert on_loop == [True, False] * 2
        conversion_contexts = list(contexts)
        png = segment.MessageSegment.image(source)
        assert png.type == "image" and png.data.startswith("base64://")
        raw = base64.b64decode(png.data.removeprefix("base64://"), validate=True)
        with Image.open(BytesIO(raw)) as decoded, original_convert("RGB") as rgb:
            assert decoded.format == "PNG" and decoded.mode == "RGB" and decoded.tobytes() == rgb.tobytes()
        shutdown_pools()
        # 0.12.6 uses the event loop's executor, independent of gsuid_core.pool.
        after_shutdown = await convert.convert_img(source)
        assert after_shutdown == jpeg and not on_loop[-1]
        return {
            "quality": quality, "jpeg": converted, "png": sha256(raw).hexdigest(),
            "contexts": conversion_contexts, "after_shutdown": sha256(after_shutdown).hexdigest(),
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
    from contracts.support.reference import COMMIT as REFERENCE_COMMIT, copy_reference
    from contracts.support.native_contract import ROOT, offline

    if args.side:
        # Windows creates a loopback wakeup socket while constructing an event
        # loop. Create it before installing the offline audit hook for plugins.
        loop = asyncio.new_event_loop()
        sys.addaudithook(offline)
        work = Path.cwd()
        resource = work / ("data" if args.side == "native" else "resources")
        if not args.image_quality:
            write_templates(resource)
        if args.image_quality:
            from contracts.media.image_contract_fixture import set_image_quality
            set_image_quality(resource, 37)
        if args.side == "native":
            sys.path.insert(0, str(work))
        else:
            sys.path.insert(0, str(args.worker or ROOT / "worker"))
            if not args.worker:
                sys.path.insert(1, str(ROOT / "packages/sayu_loader/sayu"))
            source = work / "message_fixture"
            source.mkdir()
            (source / "__init__.py").write_text(f"IMAGE = {IMAGE_URL!r}\n", "utf8")
            from sayu_compat import install

            install("message_fixture", "", work, source_root=work)
        try:
            probe = image_quality_probe(37) if args.image_quality else conversion_probe(loader=args.side == "loader")
            result = loop.run_until_complete(probe)
        finally:
            loop.close()
        if args.image_quality:
            args.output.write_text(json.dumps(result), encoding="utf8")
            return
        from gsuid_core import models, segment
        from gsuid_core.message_models import Button
        result = {**observe(models, Button), "conversion": result}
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
