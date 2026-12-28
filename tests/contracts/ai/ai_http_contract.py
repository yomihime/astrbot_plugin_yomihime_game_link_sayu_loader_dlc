"""Compare local HTTP Agent events and capture queues without running a server."""

import asyncio
from contextlib import nullcontext
from pathlib import Path
import sys
from unittest import TestCase

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


async def observe(loader):
    from gsuid_core.ai_core.http_agent import config, protocol as p
    from gsuid_core.ai_core.http_agent.capture_bot import CaptureBot
    from gsuid_core.ai_core.http_agent.runtime import make_capture_bot, register_http_agent_routes
    from gsuid_core.message_history import get_history_manager
    from gsuid_core.models import Message

    assert not config.is_http_agent_enabled()
    wire = p.encode_comment("ping") + p.encode_sse("text", {"delta": "你好\n"}, 2)
    assert p.parse_sse_chunk(wire) == [p.SseFrame("text", {"delta": "你好\n"}, 2)]
    assert not p.parse_group_id("a/b").ok and p.normalize_client_session(None) == "default"
    assert p.normalize_client_session("x" * 65) is None and p.not_found().status_code == 404
    key = dict(bot_id="test", user_id="reader", key_id="example1", user_pm=6)
    args = dict(key=key, client_session="blue", text="  hello ", images=["base64://YQ=="])
    direct = await p.build_http_agent_event(**args)
    group = await p.build_http_agent_event(**args, group_id="room")
    other = dict(key, key_id="example2", user_id="visitor")
    assert p.session_id_for_key(other, "blue", "room") == group.session_id
    assert p.session_id_for_key(other, "blue") != direct.session_id
    assert direct.is_tome and group.is_tome and direct.image_list == args["images"]
    queue = asyncio.Queue()
    bot = make_capture_bot(direct, queue)
    scope = nullcontext()
    if loader:
        from plugin_bindings import binding_scope
        from port_errors import Unsupported

        denied = TestCase().assertRaises
        assert CaptureBot(object(), direct, queue).bot is None
        event = await p.build_http_agent_event(**dict(args, key=dict(key, user_pm=0)))
        assert event.user_pm == 6
        with denied(Unsupported):
            await p.build_http_agent_event(**dict(args, images=["file:///example.png"]))
        with denied(Unsupported):
            register_http_agent_routes(None)
        with denied(Unsupported):
            await bot.target_send("blocked", "direct", "reader")
        with denied(Unsupported):
            await bot.send("unbound")
        with binding_scope("visitor", "test", True, preferences=True), denied(Unsupported):
            await bot.send("foreign")
        assert queue.empty()
        scope = binding_scope("reader", "test", True, preferences=True)

    await bot.send("preview", extra_metadata={"skip_ai_history": True})
    bot.enqueue_text_delta("first")
    bot.enqueue_text_delta(" part")
    await bot.flush_text_delta()
    assert bot.take_unsent_suffix("first part!") == "!"
    with scope:
        await bot.commit_streamed_history("first part")
        await bot.send(["<SILENCE>", "tail", Message(type="image", data="data:image/gif;base64,YQ=="), b"abc"])
        await bot.send_option("pick")
        with TestCase().assertRaisesRegex(RuntimeError, "interactive wait"):
            await bot.receive_resp("prompt")
        history = [m.content for m in get_history_manager().get_history(direct)]
        assert history[0] == "first part" and history[-2:] == ["pick", "prompt"]
    items = []
    while not queue.empty():
        item = queue.get_nowait()
        items.append([item.kind, item.text, item.encoding, item.mime, item.data, item.nbytes])
    small = asyncio.Queue(maxsize=1)
    limited = make_capture_bot(group, small)
    await limited.send(b"x" * (config.ATTACHMENT_FRAME_MAX + 1), extra_metadata={"skip_ai_history": True})
    await limited.send("full", extra_metadata={"skip_ai_history": True})
    assert limited._overflow and small.get_nowait().encoding == "omitted"
    small.put_nowait(None)
    limited.enqueue_text_delta("unfinished")
    pending = asyncio.create_task(limited.flush_text_delta())
    await asyncio.sleep(0)
    assert not pending.done()
    pending.cancel()
    with TestCase().assertRaises(asyncio.CancelledError):
        await pending
    assert small.get_nowait() is None
    await limited.flush_text_delta()
    assert small.get_nowait().text == "unfinished" and limited.consume_streamed_text("unfinished")
    return dict(wire=wire, error=p.error_response(400, "invalid", "输入").body.decode(),
                sessions=[direct.session_id, group.session_id], text=group.text, items=items, history=history)


async def exercise(side, worker):
    sys.addaudithook(offline)
    work = Path.cwd()
    if side == "native":
        sys.path.insert(0, str(work))
        return await observe(False)
    sys.path.insert(0, str(worker))
    from plugin_runtime import PluginRuntime
    from sayu_compat import install

    data = work / "data"
    install("HttpProbe", "", data, runtime_mode="package")
    runtime = PluginRuntime(data)
    runtime.install(work, "HttpProbe")
    try:
        result = await observe(True)
        from gsuid_core.ai_core.http_agent.runtime import make_capture_bot
        from gsuid_core.models import Event
        from port_errors import Unsupported

        old = make_capture_bot(Event(), asyncio.Queue())
    finally:
        await runtime.stop()
    with TestCase().assertRaises(Unsupported):
        old.enqueue_text_delta("stopped generation")
    return result


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
