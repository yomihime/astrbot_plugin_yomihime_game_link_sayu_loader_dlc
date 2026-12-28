"""Load a single offline plugin twice and compare public operations and image pixels."""

import argparse
import asyncio
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts.support.reference import COMMIT, MANIFEST_BLOBS, REFERENCE, copy_reference  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402

FIXTURE = ROOT / "tests/surface_fixture/SurfaceFixture/__init__.py"


async def native_frames(invoke_adapter, frame, followup=None, *, register=False, on_response=None, **options):
    from gsuid_core.bot import _Bot
    from gsuid_core.gss import gss
    from starlette.websockets import WebSocketState

    frames = []

    class Adapter:
        application_state = WebSocketState.CONNECTED

        async def accept(self):
            self.application_state = WebSocketState.CONNECTED

        async def close(self, code):
            self.application_state = WebSocketState.DISCONNECTED

        async def send_bytes(self, data):
            frames.append(json.loads(data))
            if len(frames) == 1 and followup:
                await invoke_adapter(bot, followup)

    adapter = Adapter()
    if register:
        bot = await gss.connect(adapter, "adapter")
    else:
        bot = _Bot("adapter", adapter)
        bot.start_send_worker()
    process = asyncio.create_task(bot._process())
    try:
        response = await invoke_adapter(bot, frame, **options)
        if on_response:
            await on_response(response)
        await asyncio.wait_for(bot.queue.join(), 10)
        await asyncio.wait_for(bot._send_queue.join(), 10)
        if options.get("http"):
            assert not frames and response is not None
            return response
        assert response is None and all(part["target_type"] == frame.user_type for part in frames)
        return frames
    finally:
        process.cancel()
        if register:
            await gss.disconnect("adapter", adapter)
            await asyncio.gather(process, return_exceptions=True)
        else:
            bot._send_task.cancel()
            await asyncio.gather(process, bot._send_task, return_exceptions=True)


async def adapter_events(plugin, runtime):
    from copy import deepcopy

    class Socket:
        async def accept(self):
            self.live = True

        async def close(self, code):
            self.live = False

    def message(text, *, receiver="test", mid="start", level=6):
        return plugin.MessageReceive(bot_id="adapter:device", bot_self_id=receiver, user_type="direct",
                                     user_id="reader", user_pm=level, msg_id=mid,
                                     content=[plugin.Message("text", text)])

    async def reconnect():
        nonlocal ws, socket
        await registry.detach("adapter", socket)
        socket = Socket()
        ws = await registry.attach("adapter", socket)

    if runtime:
        from target_transport import BoundTarget
        from port_errors import Unsupported

        registry = runtime.adapters
        socket = Socket()
        ws = await registry.attach("adapter", socket)

    async def run(frame, follow=None, *, register=False, on_response=None, **options):
        if not runtime:
            result = await native_frames(plugin.invoke_adapter, frame, follow, register=register,
                                         on_response=on_response, **options)
            if not options.get("http"):
                return [[p for p in part["content"] if p["type"] != "group"] for part in result]
            return result
        frames = []

        async def emit(parts):
            assert socket.live
            frames.append(parts)
            if follow and len(frames) == 1:
                async with registry.inbound(ws, follow, target):
                    await plugin.invoke_adapter(ws, follow)

        recipient = frame.user_id if frame.user_type == "direct" else frame.group_id
        target = BoundTarget(frame.user_type, recipient or "8", emit)
        async with registry.inbound(ws, frame, target):
            response = await plugin.invoke_adapter(ws, frame, **options)
            if on_response:
                await on_response(response)
        if options.get("http"):
            assert not frames and response is not None
            return response
        assert response is None
        return frames

    original = plugin.handler._INBOUND_SLOT_WAIT_S
    try:
        values = {}
        slots = asyncio.BoundedSemaphore(1)
        frame = message("identity", level=0)
        values["mapped"] = await run(frame, slots=slots)
        assert frame.user_pm == 2 and not slots.locked()
        assert values["mapped"][0][0]["data"] == "adapter|adapter|adapter:device|test|reader|2|False"
        values["connection"] = await run(message("connection", mid="lookup"), register=True)
        assert values["connection"] == [[dict(type="text", data="adapter|connected|probing")]]
        plugin.handler._INBOUND_SLOT_WAIT_S = 0.015
        async with slots:
            assert not await run(message("identity", mid="busy"), slots=slots)
            assert slots.locked()
        response = await run(message("identity", mid="http"), http=True)
        values["http"] = [response.bot_id, response.bot_self_id, response.target_type, response.target_id,
                          response.msg_id, response.content[0].data]
        assert values["http"][-1].endswith("|6|True")
        values["http_command"] = await check_http_commands(plugin, runtime, run, message, reconnect)
        meta = plugin.MessageReceive(bot_id="adapter", bot_self_id="events", user_type="group", msg_id="join",
                                     content=[plugin.Message("meta-group_increase", {"user_id": "reader", "group_id": 8})])
        values["meta"] = await run(meta, meta=True)
        assert values["meta"] == [[dict(type="text", data="group_increase reader 8 6")]]
        assert not await run(message("identity"), meta=True)
        plugin.dialogue_result.clear()
        values["dialogue"] = await run(message("dialogue", receiver="public"),
                                       message("selected", receiver="public", mid="follow"))
        assert [p[0]["data"] for p in values["dialogue"]] == ["choose", "saved", "done"]
        values["history"] = deepcopy(plugin.dialogue_result)
        assert values["history"]["after"]["values"]["receive"] == 2
        assert values["history"]["received"] == ["dialogue", "selected"]
        assert values["history"]["sent"] == ["choose", "saved", "done"]
        values["quoted_prefix"] = await quoted_prefix(plugin, run, message)
        gap_history = []

        @plugin.service.on_fullmatch("multi-gap", prefix=False)
        async def multi_gap(bot, event):
            # The adapter responds while the callback is between waits.
            try:
                await bot.receive_mutiply_resp(timeout=0.01)
            except TimeoutError:
                await bot.send("ready")
            await asyncio.wait_for(bot.mutiply_event.wait(), 2)
            gap_history.append(inbound_snapshot(plugin, event))
            reply = await bot.receive_mutiply_resp(timeout=1)
            gap_history.append(inbound_snapshot(plugin, event))
            bot.release_mutiply_waiter()
            await bot.send(reply.text)

        values["multi_gap"] = await run(message("multi-gap", receiver="multi"),
                                        message("queued", receiver="multi", mid="queued"))
        assert [p[0]["data"] for p in values["multi_gap"]] == ["ready", "queued"]
        assert gap_history == [(2, ["multi-gap", "queued"])] * 2, gap_history
        if runtime:
            from unittest import TestCase

            rejects = TestCase().assertRaises

            await check_multi_waiters(plugin, run, reconnect)
            with rejects(Unsupported):
                await plugin.invoke_adapter(ws, frame)
            sent = []

            async def collect(parts):
                sent.append(parts)

            target = BoundTarget("direct", "reader", collect)
            async with registry.inbound(ws, frame, target):
                frame.user_pm = 1
                with rejects(Unsupported):
                    await plugin.invoke_adapter(ws, frame)
                frame.user_pm = 2
                with rejects(Unsupported):
                    await asyncio.create_task(plugin.invoke_adapter(ws, frame))
                await plugin.invoke_adapter(ws, frame)
                with rejects(Unsupported):
                    await plugin.invoke_adapter(ws, frame)
            assert len(sent) == 1
            waiting = asyncio.Event()

            async def hold(parts):
                waiting.set()
                await asyncio.Event().wait()

            async def pending():
                request = message("identity", mid="pending")
                async with registry.inbound(ws, request, BoundTarget("direct", "reader", hold)):
                    await plugin.invoke_adapter(ws, request, slots=slots)

            async with slots:
                task = asyncio.create_task(pending())
                await asyncio.sleep(0)
                task.cancel()
                with rejects(asyncio.CancelledError):
                    await task
                assert slots.locked() and not waiting.is_set()
            task = asyncio.create_task(pending())
            try:
                await asyncio.wait_for(waiting.wait(), 2)
                assert not slots.locked()
                assert await run(message("identity", mid="parallel"), slots=slots)
                await registry.detach("adapter", socket)
                with rejects(asyncio.CancelledError):
                    await asyncio.wait_for(task, 2)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            assert not slots.locked() and not registry.inflight
            with rejects(Unsupported):
                async with registry.inbound(ws, frame, target):
                    await plugin.invoke_adapter(ws, frame)
        return values
    finally:
        plugin.handler._INBOUND_SLOT_WAIT_S = original
        if runtime:
            await registry.detach("adapter", socket)


async def check_http_commands(plugin, runtime, run, message, reconnect):
    from contextlib import nullcontext
    from unittest import TestCase
    from unittest.mock import patch
    from gsuid_core import bot as adapter
    from gsuid_core.handler import sp_config

    if runtime:
        import plugin_handler
        from service_settings import management_scope
        from target_transport import UnsupportedMessage

    replies = {}
    release, finished, silent = asyncio.Event(), asyncio.Event(), asyncio.Event()
    retained = []
    waiting, cleaned = asyncio.Event(), asyncio.Event()
    calls = []
    observed = []

    def configure(settings):
        with management_scope(writable=True) if runtime else nullcontext():
            for name, value in settings.items():
                sp_config.set_config(name, value)

    @plugin.service.on_fullmatch("local-result", prefix=False)
    async def task(bot, ev):
        calls.append(ev.msg_id)
        if ev.msg_id == "silent":
            silent.set()
            return
        if ev.msg_id == "wrong":
            ev.group_id = "other"
        if ev.msg_id == "foreign-task":
            ev.task_event = asyncio.Event()
        if ev.msg_id == "target":
            return await bot.target_send("outside", ev.user_type, ev.group_id)
        if ev.msg_id in ("blocked", "abandoned", "disconnect"):
            retained.append(bot)
            try:
                if ev.msg_id == "abandoned":
                    await bot.send("before closing")
                waiting.set()
                await asyncio.Event().wait()
            finally:
                cleaned.set()
        if ev.msg_id == "split":
            body = plugin.Message("node", [plugin.Message("text", "one"), plugin.Message("text", "two")])
        else:
            body = "answer"
        metadata = {"proactive": True} if ev.msg_id == "plain" else None
        result = await bot.send(body, at_sender=ev.msg_id == "explicit", extra_metadata=metadata, wait_recall=True)
        observed.append((result, ev.task_event.is_set(), plugin.counters(ev)["values"]["send"]))
        if ev.msg_id == "early":
            try:
                await release.wait()
            finally:
                finished.set()

    async def received(response):
        assert response.content and not finished.is_set()
        release.set()
        await asyncio.wait_for(finished.wait(), 2)

    def group(mid):
        frame = message("local-result", receiver="http-group", mid=mid)
        frame.user_type, frame.group_id = "group", "room"
        return frame

    settings = dict(ReplyWithMention=True, ReplyWithQuote=True, AtSenderPos="消息最前")
    previous = {key: sp_config.get_config(key).data for key in settings}
    rejects = TestCase().assertRaises
    try:
        configure(settings)
        with patch.object(adapter, "enable_forward", "全部拆成单独消息"):
            for mid in ("early", "explicit", "plain", "split"):
                response = await asyncio.wait_for(
                    run(group(mid), http=True, on_response=received if mid == "early" else None), 5
                )
                assert (response.target_type, response.target_id, response.msg_id) == ("group", "room", mid)
                replies[mid] = [(p.type, p.data) for p in response.content]
        assert replies["early"] == [("reply", "early"), ("at", "reader"), ("text", "\nanswer"), ("group", "room")]
        assert replies["explicit"] == [("reply", "explicit"), ("at", "reader"), ("text", "answer"), ("group", "room")]
        assert replies["plain"] == [("text", "answer"), ("group", "room")]
        assert replies["split"] == [("text", "two"), ("group", "room")]
        assert observed == [(None, True, n) for n in (1, 2, 3, 5)]
        # A handler that returns without sending does not complete an HTTP
        # request. Cancel that wait, then exercise the worker's own deadline.
        with rejects(TimeoutError):
            await asyncio.wait_for(run(group("silent"), http=True), 0.5)
        assert silent.is_set() and calls == ["early", "explicit", "plain", "split", "silent"]
        if runtime:
            with patch.object(plugin_handler, "_HTTP_TIMEOUT", 0.05), rejects(TimeoutError):
                await run(group("silent"), http=True)
            for mid in ("wrong", "foreign-task", "target"):
                with rejects(UnsupportedMessage):
                    await run(group(mid), http=True)
            for mid in ("abandoned", "blocked", "disconnect"):
                waiting.clear()
                cleaned.clear()
                if mid == "abandoned":
                    response = await asyncio.wait_for(run(group(mid), http=True), 3)
                    assert response.msg_id == mid
                else:
                    pending = asyncio.create_task(run(group(mid), http=True))
                    try:
                        await asyncio.wait_for(waiting.wait(), 3)
                        if mid == "disconnect":
                            await reconnect()
                        else:
                            pending.cancel()
                        with rejects(asyncio.CancelledError):
                            await asyncio.wait_for(asyncio.shield(pending), 3)
                    finally:
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
                assert waiting.is_set() and cleaned.is_set()
                with rejects(UnsupportedMessage):
                    await retained[-1].send("too late")
            assert not runtime.adapters.inflight
        return replies
    finally:
        release.set()
        configure(previous)


def inbound_snapshot(plugin, event):
    from gsuid_core.message_history import get_history_manager

    counters = plugin.handler.get_platform_val(event.real_bot_id, event.bot_self_id)
    records = get_history_manager().get_history(event)
    return counters["receive"], [r.content for r in records if r.role == "user"]


async def quoted_prefix(plugin, run, message):
    """A prefix must not restore the temporary media IDs replaced by history."""
    seen = []
    ids = []

    @plugin.service.on_fullmatch(("plain", "photo", "origin", "quoted"), prefix=False)
    async def inspect_quote(bot, event):
        seen.append(event.raw_text)
        if event.raw_text == "photo":
            assert event.image_id_list and not event.reply_image_id_list
        elif event.node:
            rid = event.node_media_ids[0]
            assert plugin.RM.peek(rid) == "base64://cGlj"
            ids.append(rid)
        await bot.send(event.raw_text)

    previous = plugin.handler._command_start
    try:
        plugin.handler._command_start = ["!"]
        for name in ("plain", "photo", "origin", "quoted"):
            frame = message("!" + name, receiver="quote-probe", mid=name)
            if name == "photo":
                frame.content[:0] = [plugin.Message("reply_id", "plain"), plugin.Message("image", "base64://cGlj")]
            elif name in ("origin", "quoted"):
                frame.content.insert(0, plugin.Message("node", [plugin.Message("image", "base64://cGlj")]))
                if name == "quoted":
                    frame.content.insert(0, plugin.Message("reply_id", "origin"))
            assert await run(frame) == [[dict(type="text", data=name)]]
    finally:
        plugin.handler._command_start = previous
    assert seen == ["plain", "photo", "origin", "quoted"]
    assert len(ids) == 2 and ids[0] == ids[1]
    return seen


async def check_multi_waiters(plugin, run, reconnect):
    """Exercise the authenticated frame route independently of command prompts."""
    from unittest import TestCase
    from target_transport import UnsupportedMessage

    ready, resume, released = asyncio.Event(), asyncio.Event(), asyncio.Event()
    observed = []
    snapshots = []

    def frame(text, actor="reader", group="room", receiver="survey"):
        return plugin.MessageReceive(bot_id="adapter:device", bot_self_id=receiver, user_type="group",
                                     user_id=actor, group_id=group, user_pm=6, msg_id=text,
                                     content=[plugin.Message("text", text)])

    @plugin.service.on_fullmatch("survey", prefix=False)
    async def survey(bot, event):
        observed.append((await bot.receive_mutiply_resp("ready", timeout=3)).text)
        ready.set()
        await resume.wait()
        snapshots.append(inbound_snapshot(plugin, event))
        for _ in range(2):
            observed.append((await bot.receive_mutiply_resp(timeout=1)).text)
        bot.release_mutiply_waiter()
        snapshots.append(inbound_snapshot(plugin, event))
        released.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(run(frame("survey"), frame("one")))
    try:
        await asyncio.wait_for(ready.wait(), 3)
        assert await run(frame("gate", actor="other"))
        assert await run(frame("gate", group="elsewhere"))
        assert await run(frame("gate", receiver="other"))
        assert not await run(frame("gate"))
        with TestCase().assertRaises(UnsupportedMessage):
            await run(frame("gate"))
        assert not await run(frame("three"))
        assert not await run(frame("discarded"))
        resume.set()
        await asyncio.wait_for(released.wait(), 3)
        assert observed == ["one", "gate", "three"]
        assert snapshots == [(5, ["survey", "one", "gate", "three", "discarded"])] * 2, snapshots
        assert await run(frame("gate"))
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    ready.clear()
    resume.clear()
    task = asyncio.create_task(run(frame("survey"), frame("one")))
    try:
        await asyncio.wait_for(ready.wait(), 3)
        assert not await run(frame("gate"))
        await reconnect()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
        assert task.cancelled()
        assert await run(frame("gate"))
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def dialogue(plugin, runtime):
    identity = dict(bot_id="adapter", bot_self_id="dialog", user_type="direct", user_id="actor", user_pm=6)
    if runtime:
        from plugin_interaction import Conversation
        from sayu_compat import dispatch, HANDLED_NO_OUTPUT
        from target_transport import BoundTarget

        frames = []

        async def emit(parts):
            frames.append(parts)
            if len(frames) == 1:
                conversation.accept(json.dumps(dict(
                    **identity, group_id="", msg_id="follow", content=[dict(type="text", data="selected")],
                )).encode())

        conversation = Conversation(BoundTarget("direct", "actor", emit), adapter="adapter", receiver="dialog",
                                    actor="actor", message_id="initial")
        event = dict(adapter_id="adapter", actor_id="actor", bot_self_id="dialog", conversation_kind="direct",
                     message_id="initial", group_id="")
        with conversation.open(event):
            assert await dispatch("dialogue", **event) is HANDLED_NO_OUTPUT
        assert not conversation.waiters.instances and conversation.closed
    else:
        def message(msg_id, text):
            return plugin.MessageReceive(**identity, msg_id=msg_id, content=[plugin.Message("text", text)])

        frames = [part["content"] for part in await native_frames(
            plugin.invoke_adapter, message("initial", "dialogue"), message("follow", "selected"))]
    assert [frame[0]["data"] for frame in frames] == ["choose", "saved", "done"]
    assert plugin.dialogue_result["after"]["values"]["receive"] == 2
    assert plugin.dialogue_result["received"] == plugin.dialogue_result["sent"] == [
        "dialogue", "choose", "selected", "saved", "done"
    ]
    return dict(frames=frames, history=dict(plugin.dialogue_result))


async def admission(plugin, runtime):
    from contextlib import nullcontext
    from gsuid_core import handler

    if runtime:
        from plugin_inbound import EventResources, msg_process
        from sayu_compat import dispatch_event, NoMatch
        from service_settings import management_scope

    def manage():
        return management_scope(writable=True) if runtime else nullcontext()

    async def invoke(text, *, actor="reader", at=None):
        parts = [plugin.Message("text", text)]
        if at:
            parts.append(plugin.Message("at", at))
        frame = plugin.MessageReceive(bot_id="adapter", bot_self_id="gate", user_id=actor, user_type="group",
                                      group_id="gate-room", msg_id="test", user_pm=6, content=parts)
        if not runtime:
            frames = await native_frames(plugin.invoke_adapter, frame)
            return [m["data"] for f in frames for m in f["content"] if m["type"] == "text"]
        try:
            result = await dispatch_event(msg_process(frame, EventResources()), mapped=True)
        except NoMatch:
            return []
        return [p["text"] for p in result]

    start = handler._command_start
    try:
        handler._command_start = ["!", "!!"]
        results = [await invoke(text) for text in ("gate", "!gate", "!!gate")]
        results.append(await invoke("!gate", at="38890123"))
        with manage():
            handler.set_handle(False)
        results.append(await invoke("!gate"))
        with manage():
            handler.set_handle(True)
            handler.sp_config.set_config("BlackList", ["reader"])
        results.append(await invoke("!gate"))
        with manage():
            handler.sp_config.set_config("BlackList", [])
            handler.sp_config.set_config("SameUserEventCD", 60)
        results.extend([await invoke("!gate"), await invoke("!gate"), await invoke("!gate", actor="other")])
        assert results == [[], ["reached"], [], [], [], [], ["reached"], [], ["reached"]], results
        return results
    finally:
        handler._command_start = start
        with manage():
            handler.set_handle(True)
            handler.sp_config.set_config("SameUserEventCD", 0)
            handler.sp_config.set_config("BlackList", [])


async def meta_replies(plugin, runtime):
    from contextlib import nullcontext
    from gsuid_core.handler import sp_config

    if runtime:
        from plugin_inbound import EventResources, msg_process
        from sayu_compat import dispatch_event, NoMatch
        from service_settings import management_scope

    def configure(values):
        with management_scope(writable=True) if runtime else nullcontext():
            for key, value in values.items():
                sp_config.set_config(key, value)

    async def invoke():
        frame = plugin.MessageReceive(bot_id="adapter", bot_self_id="notices", msg_id="join", user_type="group",
                                      user_id="", user_pm=6, content=[
                                          plugin.Message("meta-group_increase", {"user_id": "entrant", "group_id": 8}),
                                      ])
        if not runtime:
            replies = await native_frames(plugin.invoke_adapter, frame)
            if not replies:
                return []
            reply, = replies
            # The native adapter appends its routing segment to group replies.
            # The SDK carries that destination in the invocation instead.
            assert reply["content"][-1] == dict(type="group", data="8")
            return reply["content"][:-1]
        try:
            event = msg_process(frame, EventResources())
            assert event.group_id == "8" and event.user_type == "group"
            parts = await dispatch_event(event, mapped=True)
        except NoMatch:
            return []
        return [dict(type="text", data=part["text"]) for part in parts]

    previous = {key: sp_config.get_config(key).data for key in ("ReplyWithMention", "ReplyWithQuote", "BlackList")}
    try:
        configure(dict(ReplyWithMention=True, ReplyWithQuote=True, BlackList=["entrant"]))
        assert not await invoke()
        configure(dict(BlackList=[]))
        result = await invoke()
        assert result == [dict(type="text", data="group_increase entrant 8 6")], result
        return result
    finally:
        configure(previous)


async def forwarding(plugin, runtime):
    from gsuid_core import bot

    if runtime:
        from plugin_inbound import EventResources, msg_process
        from sayu_compat import dispatch_event, HANDLED_NO_OUTPUT

    original = bot.enable_forward
    outputs = {}
    try:
        for mode in ("全部拆成单独消息", "1", "合并为一条消息", "禁止(不发送任何消息)", "允许"):
            bot.enable_forward = mode
            text = "queue" if mode == "允许" else "pages"
            frame = plugin.MessageReceive(
                bot_id="adapter", bot_self_id="queue" if text == "queue" else "forward", user_id="reader",
                user_type="direct", msg_id=str(len(outputs)), content=[plugin.Message("text", text)],
            )
            if runtime:
                result = await dispatch_event(msg_process(frame, EventResources()), mapped=True)
                outputs[mode] = [] if result is HANDLED_NO_OUTPUT else [p["text"] for p in result]
            else:
                frames = await native_frames(plugin.invoke_adapter, frame)
                outputs[mode] = [m["data"] for f in frames for m in f["content"]]
        assert plugin.forward_counts == [3, 4, 5, 5], plugin.forward_counts
        assert plugin.queued == [["listener", 2, 2], ["first", 2], ["second", 2]], plugin.queued
        for mode in ("1", "2", "3", "全部拆成单独消息"):
            bot.enable_forward = mode
            frame = plugin.MessageReceive(
                bot_id="adapter", bot_self_id="paged", user_id="reader", user_type="direct",
                msg_id=str(len(outputs)), content=[plugin.Message("text", "paged")],
            )
            if runtime:
                result = await dispatch_event(msg_process(frame, EventResources()), mapped=True)
                items = [] if result is HANDLED_NO_OUTPUT else [part["text"] for part in result]
            else:
                frames = await native_frames(plugin.invoke_adapter, frame)
                items = [m["data"] for f in frames for m in f["content"]]
            outputs["paged/" + mode] = items
        return dict(output=outputs, counts=plugin.forward_counts, queue=plugin.queued)
    finally:
        bot.enable_forward = original


async def timeline(plugin, runtime):
    from gsuid_core.ai_core.command_aside.capture import current_command_key

    for kind in ("group", "direct"):
        frame = plugin.MessageReceive(
            bot_id="adapter", bot_self_id="receiver-" + kind, user_id="actor", user_type=kind,
            group_id="transcript" if kind == "group" else None, msg_id="command", user_pm=6,
            content=[plugin.Message("text", "timeline")],
        )
        if runtime:
            from plugin_inbound import EventResources, msg_process
            from sayu_compat import dispatch_event

            event = msg_process(frame, EventResources())
            event.WS_BOT_ID = "adapter"
            output = await dispatch_event(event, mapped=True)
            assert [list(piece) for piece in output] == [["text"], ["node"], ["image"]]
        else:
            assert len(await native_frames(plugin.invoke_adapter, frame)) == 3
        assert not current_command_key() and kind in plugin.timeline_result
    if runtime:
        from sayu_compat import dispatch

        previous = plugin.timeline_result.pop("direct")
        await dispatch("timeline", actor_id="actor", adapter_id="sdk:instance", bot_self_id="receiver-direct",
                       conversation_kind="direct", group_id="", message_id="command")
        assert plugin.timeline_result["direct"] == previous
    return plugin.timeline_result


async def command_attachments(plugin, runtime):
    from base64 import b64encode
    from io import BytesIO
    from PIL import Image

    def image(size):
        out = BytesIO()
        Image.new("RGB", size, "blue").save(out, format="PNG")
        return b64encode(out.getvalue()).decode()

    first, second = image((1, 2)), image((3, 1))
    audio, file = b64encode(b"sound").decode(), b64encode(b"received").decode()
    if runtime:
        from sayu_compat import dispatch, command_event

        identity = dict(actor_id="media-reader", adapter_id="adapter", bot_self_id="binding",
                        conversation_kind="direct", message_id="attachments")
        replies = await dispatch("inspect", **identity, attachments=[
            dict(kind="image", data=first), dict(kind="audio", data=audio),
            dict(kind="image", data=second), dict(kind="file", data=file, name="说明.txt"),
        ])
        result = [item["text"] for item in replies]
        event = command_event("inspect", **identity)
        history = runtime.orm.history
        with history.delivery(event):
            metadata = history.manager.get_history(event)[0].metadata
            ids = metadata["image_id_list"] + metadata["audio_id_list"]
            assert len(ids) == 3 and all(plugin.RM.has(rid) for rid in ids)
        event.user_id = "other-reader"
        with history.delivery(event):
            assert not any(plugin.RM.has(rid) for rid in ids)
    else:
        frame = plugin.MessageReceive(
            user_type="direct", user_id="media-reader", bot_id="adapter", bot_self_id="binding",
            msg_id="attachments", content=[
                plugin.Message("text", "inspect"), plugin.Message("image", "base64://" + first),
                plugin.Message("record", "base64://" + audio),
                plugin.Message("image", "base64://" + second), plugin.Message("file", "说明.txt|" + file),
            ],
        )
        frames = await native_frames(plugin.invoke_adapter, frame)
        result = [part["data"] for item in frames for part in item["content"]]
    assert result == ["说明.txt received"]
    return result


async def observe(plugin, runtime=None):
    from contextlib import nullcontext

    from gsuid_core.ai_core.gate import AIDisabledError

    results = {"timeline": await timeline(plugin, runtime), "dialogue": await dialogue(plugin, runtime),
               "adapter": await adapter_events(plugin, runtime),
               "attachments": await command_attachments(plugin, runtime),
               "admission": await admission(plugin, runtime), "traffic_models": await plugin.traffic_models(),
               "forwarding": await forwarding(plugin, runtime), "meta": await meta_replies(plugin, runtime)}
    provider = plugin.embedding.OpenAIEmbeddingProvider("https://example.invalid", "", "test")
    try:
        await provider.embed(["test"])
    except AIDisabledError as error:
        assert error.capability == "embedding"
        results["disabled_embedding"] = [type(error).__name__, str(error)]
    else:
        raise AssertionError("disabled embedding bypassed the AI gate")
    failures = []
    for run in (plugin.services, plugin.media, plugin.image_content, plugin.resources, plugin.colors, plugin.account_api,
                plugin.agent_extensions, plugin.registration,
                plugin.administration, plugin.mirrors, plugin.rendering):
        try:
            results[run.__name__] = await run()
        except Exception as error:
            failures.append(error)
    if failures:
        raise ExceptionGroup("plugin operations", failures)
    event = plugin.Event(bot_id="adapter", bot_self_id="receiver", user_id="one", user_type="group", group_id="room")
    with runtime.orm.history.delivery(event) if runtime else nullcontext():
        results["pinned_media"] = await plugin.pinned_media()
        results["forwarded_media"] = await plugin.forwarded_media()
    return results


async def check_delivery_media(plugin, runtime):
    from plugin_inbound import EventResources, msg_process
    from port_errors import Unsupported
    from sayu_compat import dispatch_event

    def incoming(actor, group):
        frame = plugin.MessageReceive(
            user_id=actor, user_type="group", bot_id="adapter", bot_self_id="receiver", group_id=group,
            content=[plugin.Message("text", "media"), plugin.Message("image", "base64://aW1hZ2U=")],
        )
        return msg_process(frame, EventResources())

    event = incoming("one", "room")
    assert await dispatch_event(event, mapped=True) == [{"text": "image"}]
    rm = plugin.RM
    assert not rm.has(event.image_id)
    history = runtime.orm.history
    with history.delivery(event):
        assert await rm.get(event.image_id) == b"image"
        data = (plugin.get_res_path(plugin.NAME) / "input.png").read_bytes()
        assert await rm.pin_group_image(event.image_id, "room", data)
        assert rm.count_pinned_groups() == 1
        try:
            await rm.pin_group_image(event.image_id, "elsewhere", data)
        except Unsupported:
            pass
        else:
            raise AssertionError("foreign group media write accepted")
    for other in (incoming("two", "room"), incoming("one", "elsewhere")):
        with history.delivery(other):
            assert not rm.has(event.image_id, group_id=other.group_id)
            assert rm.count_pinned_groups() == 0 and rm.resource_count == 0

    frame = plugin.MessageReceive(
        user_id="sender", user_type="group", bot_id="adapter", bot_self_id="receiver", group_id="group",
        content=[plugin.Message("text", "forward"), plugin.Message("node", [
            plugin.Message("image", "photo"), plugin.Message("record", "clip")])],
    )
    node = msg_process(frame, EventResources())
    assert await dispatch_event(node, mapped=True) == [{"text": "photo|clip"}]
    rid = node.node_media_ids[0]
    with history.delivery(incoming("other", "group")):
        assert not plugin.handler.get_platform_val(None, None)["command"]
        assert not history.manager.get_history(node)
        assert not rm.has(rid)
        rm.unregister(rid)
        assert not plugin.handler.RM.has(rid)
    with history.delivery(node):
        assert rm.peek(rid) == "photo"
        assert plugin.handler.get_platform_val(None, None)["command"] == 1
        incoming_record, reply = history.manager.get_history(node)
        assert incoming_record.role == "user" and reply.content == "photo|clip"
        decoded = await plugin.handler.msg_process(frame)
        before = dict(decoded.node_media_ids)
        count = rm.resource_count
        assert await dispatch_event(decoded, mapped=True) == [{"text": "photo|clip"}]
        assert decoded.node_media_ids == before and rm.resource_count == count


async def phase(mode, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    if mode == "native":
        sys.path.insert(0, str(root))
        from gsuid_core.server import GsServer

        server = GsServer()
        entry, = server.load_plugin(root / "gsuid_core/plugins/SurfaceFixture")
        plugin = server.cached_import(*entry)
        return await observe(plugin)

    sys.path.insert(0, str(worker))
    import sayu_compat
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from service_settings import management_scope

    source = root / "source"
    data = root / "data"
    sayu_compat.install("SurfaceFixture", "fixture", data, source_root=source, runtime_mode="package")
    runtime = PluginRuntime(data, on_import_error=lambda name, exc: traceback.print_exception(exc))
    finders = list(sys.meta_path)
    with management_scope(writable=True):
        await runtime.start(source, "SurfaceFixture")
    try:
        assert len(runtime.modules) == 1 and not any(runtime.modules.values()), runtime.modules
        assert not runtime.hook_errors
        plugin = sys.modules[next(iter(runtime.modules))]
        result = await observe(plugin, runtime)
        await check_delivery_media(plugin, runtime)
        for action in (
            lambda: plugin.image_tools.image_to_base64(root / "outside.png"),
            lambda: plugin.image_tools.normalize_image_to_url_or_data(root / "outside.png"),
            lambda: plugin.zip_safe.single_root(root),
            lambda: plugin.zip_safe.extract_zip_safe(root / "outside.zip", data / "outside"),
            lambda: plugin.zip_safe.single_root(plugin.get_res_path()),
        ):
            try:
                action()
            except Unsupported:
                continue
            raise AssertionError("archive operation outside the private resource subtree")
        saved_hook = plugin.hooks.on_agent_hook(plugin.hooks.AgentHookPoint.AFTER_RUN)
        saved_command = plugin.service.on_keyword("late")
        saved_prefixes = plugin.sv.get_plugin_prefixs(plugin_name=plugin.NAME)
        saved_tool = plugin.register.ai_tools()
        from gsuid_core.utils.api.mys_api import mys_api

        for run in (
            mys_api.create_qrcode_url, mys_api.create_hyp_qrcode_url,
            lambda: mys_api.check_qrcode("fixture", "sample", "example"),
            lambda: mys_api.check_hyp_qrcode("sample", "example"),
            lambda: plugin.mirror.get_remote_url(root),
            lambda: plugin.mirror.get_all_plugins_git_info(probe=True),
            lambda: plugin.html.render_text_to_bytes("test", css_path=str(root / "outside.css")),
            lambda: plugin.html.render_md_to_bytes(md_path=str(root / "outside.md")),
            lambda: plugin.html.render_html_to_bytes('<pre class="mermaid">graph TD; A-->B</pre>'),
            plugin.webconsole.setup_frontend_b,
            lambda: plugin.image_tools.change_ev_image_to_bytes(str(root / "outside.png")),
        ):
            try:
                await run()
            except Unsupported:
                continue
            raise AssertionError("unscoped resource access accepted")
        with management_scope(writable=True):
            try:
                plugin.ai_config.set_config("enable", True)
            except Unsupported:
                pass
            else:
                raise AssertionError("inference backend enabled without a grant")
            # StringConfig exposes mutable items inside management_scope.
            # A mutated flag cannot authorize execution or be persisted.
            item = plugin.ai_config["enable"]
            item.data = True
            try:
                for action in (plugin.hooks.hooks_enabled, plugin.ai_config.write_config,
                               plugin.ai_config.sort_config, lambda: saved_tool(plugin.query),
                               lambda: plugin.register.ai_alias("example", "alias")):
                    try:
                        action()
                    except Unsupported:
                        continue
                    raise AssertionError("in-place config mutation enabled the AI backend")
            finally:
                item.data = False
        buttons = runtime.buttons
        from gsuid_core.utils.plugins_config.gs_config import StringConfig
        from gsuid_core.utils.plugins_config.models import GsButtonConfig, ButtonState

        endpoint = "/api/fixture"
        gate = asyncio.Event()

        async def pending(report):
            gate.set()
            await asyncio.Event().wait()

        with management_scope(writable=True):
            settings = StringConfig("test action", plugin.get_res_path(plugin.NAME) / "actions.json",
                                    {"step": GsButtonConfig("Step", "Fixture", ButtonState(), endpoint, "Start")})
            buttons.register_config_button(endpoint, pending)
        try:
            await buttons.dispatch("POST", endpoint)
        except Unsupported:
            pass
        else:
            raise AssertionError("ordinary chat started a configuration action")
        with management_scope(writable=True):
            assert (await buttons.dispatch("POST", endpoint))["status"] == 0
            await asyncio.wait_for(gate.wait(), 2)
            task = buttons.running_task(endpoint)
            assert (await buttons.dispatch("GET", endpoint))["data"]["phase"] == "running"
    finally:
        await runtime.stop()
    assert task.cancelled() and not buttons._tasks
    with management_scope(writable=True):
        for action in (settings.write_config, lambda: buttons.register_config_button(endpoint, pending)):
            try:
                action()
            except Unsupported:
                continue
            raise AssertionError("retired configuration still accepted writes")
    assert sys.meta_path == finders
    assert plugin.RM._cleanup_task is None
    try:
        plugin.zip_safe.single_root(data / "resources" / plugin.NAME)
    except Unsupported:
        pass
    else:
        raise AssertionError("retired archive scope accepted a path")
    for action in (plugin.query, plugin.service.TL["command"]["fixedcheck"].func):
        try:
            await action(None, plugin.Event(user_id="actor"))
        except Unsupported:
            continue
        raise AssertionError("stopped command was still executable")
    with management_scope(writable=True):
        try:
            saved_prefixes.append("late")
        except Unsupported:
            pass
        else:
            raise AssertionError("a stopped generation retained write access to service settings")
    for callback in (plugin.register.get_manual_entities, plugin.html.get_registered_html_fonts,
                     lambda: plugin.handler.get_platform_val(None, None),
                     lambda: plugin.handler.core_config.get_config("LANGUAGE"),
                     lambda: plugin.handler.set_handle(True),
                     lambda: plugin.RM.register(b"late"),
                     plugin.hooks.hook_count, plugin.kits.list_kits, lambda: saved_tool(plugin.query),
                     lambda: saved_hook(plugin.query), lambda: saved_command(plugin.query),
                     lambda: plugin.sv.get_plugin_prefix(plugin_name=plugin.NAME),
                     plugin.embedding_registry.list_external_providers, plugin.embedding.reset_embedding_provider,
                     plugin.entity_index.get_entity_index,
                     lambda: plugin.site.register_admin(plugin.GsAdminModel),
                     plugin.mirror.get_available_mirrors):
        try:
            callback()
        except Unsupported:
            continue
        raise AssertionError("retired module remained accessible")
    return result


def compare(worker, digest):
    with ZipFile(worker) as archive:
        assert b"PACKAGE = 'SurfaceFixture'" in archive.read("game_profile.py")
    receipt = dict(reference=COMMIT, worker_sha256=digest, fixture_sha256=sha256(FIXTURE.read_bytes()).hexdigest())
    failures = []
    with tempfile.TemporaryDirectory(prefix="surface-") as folder:
        for mode in ("native", "loader"):
            work = Path(folder) / mode
            work.mkdir()
            if mode == "native":
                receipt["sources"] = copy_reference(REFERENCE, work)
                assert receipt["sources"]["verified_blobs"] == MANIFEST_BLOBS
                source = work / "gsuid_core/plugins"
            else:
                source = work / "source"
            target = source / "SurfaceFixture/__init__.py"
            target.parent.mkdir(parents=True)
            target.write_bytes(FIXTURE.read_bytes())
            output = work / "result.json"
            child = subprocess.run([sys.executable, "-IB", "-X", "utf8", str(Path(__file__).resolve()),
                            "--worker", str(worker), "--sha256", digest, "--child", mode,
                            "--output", str(output)], cwd=work, timeout=160)
            if child.returncode:
                failures.append((mode, child.returncode))
                continue
            assert target.read_bytes() == FIXTURE.read_bytes()
            receipt[mode] = json.loads(output.read_bytes())
    if failures:
        raise AssertionError(f"fixture failed: {failures}")
    return receipt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--child", choices=["native", "loader"])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if sha256(args.worker.read_bytes()).hexdigest() != args.sha256:
        parser.error("worker digest mismatch")
    if args.child:
        result = asyncio.run(phase(args.child, args.worker))
    else:
        result = compare(args.worker.resolve(), args.sha256)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
    if not args.child and result["native"] != result["loader"]:
        raise AssertionError("native and Loader observations differ")
