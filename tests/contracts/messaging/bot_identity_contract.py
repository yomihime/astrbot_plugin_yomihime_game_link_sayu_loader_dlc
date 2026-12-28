"""Compare native adapter identity and the SDK text projection using synthetic bots."""

import argparse
import asyncio
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.reference import COMMIT as REFERENCE_COMMIT, REFERENCE, copy_reference
from contracts.support.native_contract import offline


def wires():
    def wire(name, connection="socket-a", adapter="fixture:bridge", **values):
        body = dict(bot_id=adapter, msg_id=name, user_type="group", group_id="room",
                    user_id="actor", user_pm=6)
        body.update(values)
        return connection, json.dumps(body).encode()

    text = {"type": "text", "data": "  identity probe  "}
    quote = {"type": "reply_id", "data": "prior"}
    at = {"type": "at", "data": 42}
    return {
        "bot_a": wire("a", bot_self_id="42", content=[quote, at, text]),
        "bot_b": wire("b", bot_self_id="73", content=[quote, at, text]),
        "same_bot_other_connection": wire("c", "socket-b", bot_self_id="42", content=[quote, at, text]),
        "same_bot_other_adapter": wire("d", adapter="other:bridge", bot_self_id="42", content=[quote, at, text]),
        "same_adapter_family": wire("k", adapter="fixture:second", bot_self_id="42", content=[quote, at, text]),
        "late_self_mention": wire("e", bot_self_id="42", content=[quote, text, at]),
        "text_identity_not_numeric": wire("l", bot_self_id="0042", content=[at, text]),
        "self_sender_no_mention": wire("f", bot_self_id="42", user_id="42", content=[text]),
        "direct_missing": wire("g", user_type="direct", group_id=None, content=[text]),
        "direct_empty": wire("h", user_type="direct", group_id=None, bot_self_id="", content=[text]),
        "self_from_wrong_fields": wire("i", WS_BOT_ID="untrusted", real_bot_id="untrusted",
                                       sender={"bot_self_id": "42"}, content=[at, text]),
        "invalid_self_type": wire("j", bot_self_id=42, content=[at, text]),
    }


def sdk_inputs():
    def request(text="  identity @42 [图片]  ", **values):
        return dict(text=text, actor_id="actor", adapter_id="fixture:bridge", message_id="invocation",
                    conversation_kind="direct", **values)

    return {
        "bot_a": request(bot_self_id="42"),
        "bot_b": request(bot_self_id="73"),
        "omitted": request(),
        "empty": request(bot_self_id=""),
        "group": {**request(bot_self_id="42", conversation_id="room"), "conversation_kind": "group"},
        "other_adapter": {**request(bot_self_id="42"), "adapter_id": "other:bridge"},
        "actor_is_bot": {**request(bot_self_id="42"), "actor_id": "42"},
    }


def observation(bot, ev):
    import msgspec
    from gsuid_core.bot import call_bot

    assert bot.ev is ev
    assert call_bot() is bot
    assert bot.bot_self_id == ev.bot_self_id and bot.bot_id == ev.bot_id
    single = deepcopy(ev)
    single.msg_id = "other-message"
    single.text = "different"
    assert single == ev and hash(single) == hash(ev)
    return {
        "bot": {key: getattr(bot, key) for key in ("bot_self_id", "bot_id", "session_id", "uid", "temp_gid", "bid")},
        "event": {
            **{key: getattr(ev, key) for key in (
                "bot_self_id", "bot_id", "real_bot_id", "WS_BOT_ID", "session_id", "user_id",
                "group_id", "user_type", "msg_id", "user_pm", "is_tome", "at_bot", "at", "at_list",
                "reply_id", "quote_auto_at", "text", "raw_text",
            )},
            "content": msgspec.to_builtins(ev.content),
        },
    }


def identity_matrix(events):
    result = {}
    for first, second in (("bot_a", "bot_b"), ("bot_a", "same_bot_other_connection"),
                          ("bot_a", "same_bot_other_adapter"), ("bot_a", "same_adapter_family"),
                          ("direct_missing", "direct_empty")):
        a, b = events[first], events[second]
        result[f"{first}/{second}"] = [a == b, a.session_id == b.session_id]
    assert list(result.values()) == [[False, False]] * 3 + [[True, True]] * 2
    return result


async def native(work):
    sys.path.insert(0, str(work))
    from gsuid_core.utils.database import base_models as db

    await db.init_database()
    from gsuid_core import handler
    from gsuid_core.bot import Bot, _Bot
    from gsuid_core.models import Message, MessageReceive
    from gsuid_core.server import core_shutdown_execute
    from gsuid_core.utils.database.startup import ensure_core_database_tables

    await ensure_core_database_tables()
    wire_results, events, sdk = {}, {}, {}
    original_parse = handler.msg_process
    for name, (connection, raw) in wires().items():
        message = handler.decode_inbound_frame(raw, connection)
        if message is None:
            assert name == "invalid_self_type"
            wire_results[name] = None
            continue
        inbound = []

        async def capture(msg):
            ev = await original_parse(msg)
            inbound.append(ev)
            return ev

        socket = _Bot(connection, None)
        with (
            patch.object(handler, "msg_process", capture),
            patch.object(handler, "_schedule_user_group_write", lambda *args: None),
        ):
            await handler.handle_event(socket, message)
        ev, = inbound
        assert ev.WS_BOT_ID == socket.bot_id == connection
        bot = Bot(socket, ev)
        events[name] = ev
        wire_results[name] = observation(bot, ev)

        # Native Bot.send uses the full adapter route and the captured bot account
        # in its original adapter arguments; WebChat does not invent such a frame.
        async def send(message, kind, target, adapter, self_id, msg_id, *rest, **options):
            assert (message, kind, target) == ("identity observed", ev.user_type, ev.group_id or ev.user_id)
            assert (adapter, self_id, msg_id) == (ev.real_bot_id, ev.bot_self_id, ev.msg_id)

        with patch.object(socket, "target_send", send):
            await bot.send("identity observed")

    for name, r in sdk_inputs().items():
        room = r["conversation_id"] if r["conversation_kind"] == "group" else None
        msg = MessageReceive(bot_id=r["adapter_id"], msg_id=r["message_id"], user_id=r["actor_id"],
                             user_type=r["conversation_kind"], group_id=room,
                             content=[Message("text", r["text"])])
        if "bot_self_id" in r:
            msg.bot_self_id = r["bot_self_id"]
        ev = await original_parse(msg)
        # SDK adapter identity is intentionally opaque and has no native socket.
        assert ev.WS_BOT_ID is None and ev.bot_id == r["adapter_id"].partition(":")[0]
        ev.WS_BOT_ID, ev.bot_id = "", r["adapter_id"]
        sdk[name] = observation(Bot(_Bot("unused", None), ev), ev)
    await core_shutdown_execute()
    await db.engine.dispose()
    return wire_results, events, sdk


async def loader(work, worker):
    sys.path.insert(0, str(worker))
    from plugin_inbound import EventResources, decode_adapter_event
    from sayu_compat import Bot, dispatch, install

    install("IdentityFixture", "", work, source_root=work)
    from gsuid_core.sv import SV

    wire_results, events, sdk = {}, {}, {}
    for name, (connection, raw) in wires().items():
        ev = decode_adapter_event(raw, connection_id=connection, resources=EventResources())
        if ev is None:
            assert name == "invalid_self_type"
            wire_results[name] = None
            continue
        events[name] = ev
        wire_results[name] = observation(Bot(None, ev), ev)

    captures = []
    service = SV("identity-probe")

    @service.on_prefix("identity", prefix=False, block=True)
    async def probe(bot, ev):
        captures.append(observation(bot, ev))
        await bot.send("identity observed")

    for name, r in sdk_inputs().items():
        assert await dispatch(**r) == [{"text": "identity observed"}]
        outcome, = captures
        captures.clear()
        # The registered prefix consumes the leading keyword in ev.text only.
        assert outcome["event"]["text"] == "@42 [图片]"
        outcome["event"]["text"] = outcome["event"]["raw_text"]
        sdk[name] = outcome
    return wire_results, events, sdk


async def observe_side(side, worker):
    sys.addaudithook(offline)
    work = Path.cwd()
    wires, events, sdk = await (native(work) if side == "native" else loader(work, worker))
    a, b = wires["bot_a"], wires["bot_b"]
    assert a["bot"]["session_id"] == b["bot"]["session_id"]
    assert a["event"]["at_bot"] and a["event"]["is_tome"] and a["event"]["quote_auto_at"]
    assert not a["event"]["at_list"] and not any(m["type"] == "at" for m in a["event"]["content"])
    assert not b["event"]["at_bot"] and b["event"]["at_list"] == ["42"]
    assert b["event"]["content"][1] == {"type": "at", "data": 42}
    assert not wires["late_self_mention"]["event"]["quote_auto_at"]
    assert wires["text_identity_not_numeric"]["event"]["at_list"] == ["42"]
    assert not wires["self_sender_no_mention"]["event"]["is_tome"]
    assert wires["self_from_wrong_fields"]["event"]["bot_self_id"] == ""
    assert wires["self_from_wrong_fields"]["event"]["WS_BOT_ID"] == "socket-a"
    assert sdk["bot_a"]["event"]["bot_self_id"] == "42" and sdk["bot_b"]["event"]["bot_self_id"] == "73"
    assert sdk["bot_a"]["event"]["session_id"] != sdk["bot_b"]["event"]["session_id"]
    assert sdk["omitted"] == sdk["empty"]
    for case in sdk.values():
        ev = case["event"]
        assert ev["group_id"] == ("room" if ev["user_type"] == "group" else None)
        assert ev["WS_BOT_ID"] == "" and ev["bot_id"] == ev["real_bot_id"]
        assert not ev["at_bot"] and not ev["at_list"]
        assert ev["content"] == [{"type": "text", "data": "  identity @42 [图片]  "}]
    return {"adapter_wires": wires, "adapter_session_equivalence": identity_matrix(events), "sdk_text": sdk}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--side", choices=("native", "loader"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    worker = args.worker.resolve()
    if args.side:
        report = asyncio.run(observe_side(args.side, worker))
        args.output.write_text(json.dumps(report, ensure_ascii=False), encoding="utf8")
        return
    result = {"reference": REFERENCE_COMMIT, "worker_sha256": hashlib.sha256(worker.read_bytes()).hexdigest()}
    with TemporaryDirectory(prefix="sayu-bot-identity-") as temp:
        for side in ("native", "loader"):
            folder = Path(temp) / side
            folder.mkdir()
            if side == "native":
                result["reference_blobs"] = copy_reference(args.reference.resolve(), folder)
            report = folder / "result.json"
            subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()),
                            "--side", side, "--worker", str(worker), "--output", str(report)],
                           cwd=folder, check=True)
            result[side] = json.loads(report.read_bytes())
    for plane, cases in result["native"].items():
        for name, value in cases.items():
            actual = result["loader"][plane][name]
            assert actual == value, (plane, name, value, actual)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
    print("Matched native/Loader bot identity, legacy Bot sessions, adapter mentions and SDK text delivery.")


if __name__ == "__main__":
    main()
