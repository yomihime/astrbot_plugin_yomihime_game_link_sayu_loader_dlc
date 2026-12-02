"""Compare plugin event identity, message wire schemas and button construction."""

import argparse
from hashlib import sha256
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
        ],
        "sessions": [first.session_id, direct.session_id, types.Event().session_id],
        "metadata": [
            first.get_meta("reason"),
            changed.get_meta("reason", "unavailable"),
            len(changed.content),
        ],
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--worker", type=Path, help="Run the Loader half from this worker archive")
    parser.add_argument("--side", choices=("native", "loader"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from native_contract import ROOT, REFERENCE_COMMIT, copy_reference, offline

    if args.side:
        sys.addaudithook(offline)
        work = Path.cwd()
        if args.side == "native":
            sys.path.insert(0, str(work))
        else:
            sys.path.insert(0, str(args.worker or ROOT / "worker"))
            from sayu_compat import install

            install("message_fixture", "", work, source_root=work)
        from gsuid_core import models, segment
        from gsuid_core.message_models import Button
        result = observe(models, Button)
        path = work / "media.bin"
        path.write_bytes(b"media")
        result["segments"] = segments(segment, Button, path)
        result["node_helpers"] = node_helpers(models)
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
                sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()),
                "--side", side, "--reference", str(work), "--output", str(result),
            ]
            if worker and side == "loader":
                command.extend(["--worker", str(worker)])
            subprocess.run(command, cwd=work, check=True)
            report[side] = json.loads(result.read_bytes())
    assert report["native"] == report["loader"]
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
