"""A plugin-owned adapter and session consume real background tool completions."""

import asyncio
from types import SimpleNamespace


def probes(script):
    return (
        ("ai_core.async_delivery", script, (
            "has_live_async_channel resolve_live_bot resolve_live_session build_delivery_event "
            "build_delivery_event_from sanitize_fallback_spoken build_delivery_hints"
        )),
        ("ai_core.background_tools", script, (
            "should_detach_background run_with_background_grace cancel_background_tools_for_names "
            "shutdown_background_tools"
        )),
        ("ai_core.meme.selector", script, "commit_pick"),
    )


async def check_background(ev, session, *, loader):
    from gsuid_core.ai_core import async_delivery as delivery, background_tools as tasks
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.bot import Bot

    sid = ev.session_id
    clean = delivery.build_delivery_event_from(ev)
    assert clean.session_id == sid and clean.msg_id == "" and not clean.raw_text
    assert await delivery.resolve_live_session(sid, clean, None) is session
    assert not delivery.has_live_async_channel(ev, None)
    assert delivery.resolve_live_bot("", ev, None) is None
    adapter = SimpleNamespace(bot=object())
    bot = Bot(adapter, ev)
    context = ToolContext(bot=bot, ev=ev, parent_session_id=sid)
    ctx = SimpleNamespace(deps=context)
    assert delivery.resolve_live_bot("", clean, bot).bot is adapter
    assert tasks.should_detach_background(context)
    for extra in ({"return_mode": "return"}, {"source": "mcp_server"}, {"parent_create_by": "TEST"}):
        assert not tasks.should_detach_background(ToolContext(bot=bot, ev=ev, extra=extra))
    if loader:
        from sayu_api.connection import CommandChannel

        reply = Bot(SimpleNamespace(bot=CommandChannel(None)), ev)
        assert not delivery.has_live_async_channel(ev, reply)
        assert delivery.resolve_live_bot("", ev, reply) is None

    calls, wakes = [], []
    release = asyncio.Event()
    received = asyncio.Event()

    async def run(*, user_message, bot, ev, return_mode, is_framework_injection):
        assert bot.bot is adapter and ev.session_id == sid and not ev.msg_id
        wakes.append(("nested-result" in user_message, return_mode, is_framework_injection))
        received.set()
        return ""

    session.persona_name = None
    session.last_run_sent_visible_reply = session.last_run_sent_image = False
    session.run = run

    async def compute():
        calls.append("start")
        if loader:
            from plugin_bindings import _current
            from target_transport import current_reply

            assert current_reply() is None and _current.get() is None
        await release.wait()
        return "nested-result"

    async def dispatch(name, *, grace=0):
        return await tasks.run_with_background_grace(
            name=name, label="read", ctx=ctx, call=compute, timeout=10, grace_seconds=grace,
            track_health=False, raw_passthrough=True, args_key="same",
        )

    try:
        finished, ack = await dispatch("read")
        assert not finished and ack
        again, repeated = await dispatch("read")
        assert not again and repeated != ack and calls == ["start"]
        release.set()
        await asyncio.wait_for(received.wait(), timeout=5)
        assert wakes == [(True, "by_bot", True)]
        immediate = await dispatch("ready", grace=5)
        assert immediate == (True, "nested-result")
        release.clear()
        assert not (await dispatch("revoked"))[0]
        assert tasks.cancel_background_tools_for_names(["different"]) == 0
        assert tasks.cancel_background_tools_for_names(["revoked"]) == 1
        assert not (await dispatch("end"))[0]
        assert await tasks.shutdown_background_tools() == 1
        assert len(wakes) == 1
        return [calls, wakes, immediate, delivery.sanitize_fallback_spoken("result\nartifact: hidden")]
    finally:
        release.set()
        await tasks.shutdown_background_tools()
