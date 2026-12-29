"""HTTP Agent events, capture queues, run cancellation, persona routing and inbound history."""

import asyncio
import os
from contextlib import nullcontext
from types import SimpleNamespace
from unittest import TestCase

from contracts.ai.fixtures import installed, select_side
from contracts.support.worker_cases import denied, denied_call, refused


def probes(script="tests/contracts/ai/ai_http_contract.py::ai_http_runs"):
    return (("ai_core.http_agent.runtime", script, """
        ActiveRun register_run bind_agent get_run discard_run runs_for_session cancel_run cancel_session_runs
        set_http_persona_override get_http_persona_override clear_http_persona_override PersonaResolveError
        peek_bound_persona resolve_http_persona attach_inbound_tracks
    """),)


BASE_KEY = dict(bot_id="test", user_id="reader", key_id="example1", user_pm=6)


async def observe_http(loader):
    from gsuid_core.ai_core.http_agent import config
    from gsuid_core.ai_core.http_agent import protocol as p
    from gsuid_core.ai_core.http_agent.capture_bot import CaptureBot
    from gsuid_core.ai_core.http_agent.runtime import (
        make_capture_bot,
        register_http_agent_routes,
    )
    from gsuid_core.message_history import get_history_manager
    from gsuid_core.models import Message

    assert not config.is_http_agent_enabled()
    wire = p.encode_comment("ping") + p.encode_sse("text", {"delta": "你好\n"}, 2)
    assert p.parse_sse_chunk(wire) == [p.SseFrame("text", {"delta": "你好\n"}, 2)]
    assert not p.parse_group_id("a/b").ok and p.normalize_client_session(None) == "default"
    assert p.normalize_client_session("x" * 65) is None and p.not_found().status_code == 404
    key = dict(BASE_KEY)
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

        assert CaptureBot(object(), direct, queue).bot is None
        event = await p.build_http_agent_event(**dict(args, key=dict(key, user_pm=0)))
        assert event.user_pm == 6
        await denied(lambda: p.build_http_agent_event(**dict(args, images=["file:///example.png"])))
        denied_call(lambda: register_http_agent_routes(None))
        await denied(lambda: bot.target_send("blocked", "direct", "reader"))
        await denied(lambda: bot.send("unbound"))
        with binding_scope("visitor", "test", True, preferences=True), refused():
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


raises = TestCase().assertRaises
KEY = dict(BASE_KEY, persona="", revoked=False)


async def lifecycle(api, sid, other, loader):
    runs = []
    try:
        for rid, session in (("one", sid), ("two", sid), ("three", other)):
            task = asyncio.create_task(asyncio.Event().wait())
            run = api.ActiveRun(rid, KEY["key_id"], session, task)
            runs.append(run)
            api.register_run(run)
            agent = SimpleNamespace(_cancel_generation=asyncio.Event())
            api.bind_agent(rid, agent)
            assert api.get_run(rid) is run and run.agent is agent
        await asyncio.sleep(0)
        if loader:
            from plugin_bindings import binding_scope
            from target_transport import command_reply

            with binding_scope("visitor", "test", True, preferences=True):
                assert api.get_run("one") is None
                await denied(lambda: api.cancel_run(runs[0]))
                denied_call(lambda: api.get_http_persona_override(sid))
                with refused():
                    api.register_run(api.ActiveRun("four", KEY["key_id"], sid.replace("reader", "visitor"),
                                                   runs[0].turn_task))
            denied_call(lambda: api.register_run(runs[0]))
            route = dict(actor_id="reader", adapter_id="test", bot_self_id="example1_b",
                         message_id="fixture", conversation_kind="direct")
            with command_reply(route, ordered=False):
                assert api.get_run("three") is runs[2]
                denied_call(lambda: api.get_run("one"))
                denied_call(lambda: api.discard_run("one"))
            saved = runs[0].turn_task
            runs[0].turn_task = runs[2].turn_task
            await denied(lambda: api.cancel_run(runs[0]))
            runs[0].turn_task = saved
        order = [r.run_id for r in api.runs_for_session(sid)]
        assert order == ["one", "two"]
        await api.cancel_session_runs(sid, except_run_id="two")
        assert api.get_run("one") is None and api.runs_for_session(sid) == [runs[1]]
        assert runs[0].agent._cancel_generation.is_set() and runs[0].turn_task.cancelled()
        assert all(not r.turn_task.done() for r in runs[1:])
        await api.cancel_run(runs[1])
        assert api.get_run("two") is runs[1]
        api.discard_run("two")
        api.discard_run("two")
        await api.cancel_session_runs(other)
        assert not api.runs_for_session(sid) and not api.runs_for_session(other)
        return order, [(r.turn_task.cancelled(), r.agent._cancel_generation.is_set()) for r in runs]
    finally:
        for run in runs:
            run.turn_task.cancel()
        await asyncio.gather(*(r.turn_task for r in runs), return_exceptions=True)


async def personas(api, event, other):
    from gsuid_core.ai_core import ai_router
    from gsuid_core.ai_core.persona import PERSONA_PATH, Persona
    from gsuid_core.ai_core.persona import persona_config_manager as manager
    from gsuid_core.ai_core.session_registry import get_ai_session_registry

    sid = event.session_id
    for name in ("Pilot", "Rose"):
        await Persona.get(name).save_content("Local role")
    assert manager.set_channel_scopes("Rose", private_scope="all")[0]
    registry = get_ai_session_registry()
    assert not api.peek_bound_persona(sid)
    for key, expected in ((KEY, "Rose"), (dict(KEY, persona="Pilot"), "Pilot")):
        assert api.resolve_http_persona(session_id=sid, key=key, requested=None) == expected
    assert api.get_http_persona_override(sid) is None
    errors = []
    for key, requested in ((KEY, "missing"), (dict(KEY, persona="Pilot"), "Rose")):
        with raises(api.PersonaResolveError) as failure:
            api.resolve_http_persona(session_id=sid, key=key, requested=requested)
        errors.append((failure.exception.status, failure.exception.code))
        assert api.get_http_persona_override(sid) is None
    pinned = api.resolve_http_persona(session_id=sid, key=KEY, requested=" Pilot ")
    assert pinned == manager.get_persona_for_session(sid) == "Pilot"
    assert manager.get_persona_for_session(other) == "Rose"
    session = SimpleNamespace(persona_name=pinned, _session_logger=None,
                              persona_source_mtime=ai_router._get_persona_mtime(pinned))
    registry.set_ai_session(sid, session)
    assert await ai_router.get_ai_session(event) is session
    assert api.peek_bound_persona(sid) == "Pilot"
    with raises(api.PersonaResolveError) as failure:
        api.resolve_http_persona(session_id=sid, key=KEY, requested="Rose")
    errors.append((failure.exception.status, failure.exception.code))
    assert errors == [(422, "persona_unbound"), (403, "persona_forbidden"), (409, "persona_pinned")]
    # Verify the router detects a real file change without instantiating a model.
    await Persona.get(pinned).save_content("Updated local role")
    updated = session.persona_source_mtime + 2
    os.utime(PERSONA_PATH / pinned / "persona.md", (updated, updated))
    assert ai_router._check_persona_changed(session, manager.get_persona_for_session(sid))
    assert await Persona.get(pinned).load_content() == "Updated local role"
    assert registry.remove_ai_session(sid)
    assert api.clear_http_persona_override(sid) and not api.clear_http_persona_override(sid)
    assert manager.get_persona_for_session(sid) == "Rose"
    api.set_http_persona_override(sid, pinned)
    return pinned, errors, manager.get_persona_for_session(sid)


async def observe_http_runs(loader):
    from gsuid_core.ai_core import hooks
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.http_agent import protocol
    from gsuid_core.ai_core.http_agent import runtime as api
    from gsuid_core.message_history import get_history_manager

    ev = await protocol.build_http_agent_event(key=KEY, client_session="a", text="  hello  ", images=[])
    sid = ev.session_id
    other = protocol.session_id_for_key(KEY, "b")
    queue = asyncio.Queue()
    bot = api.make_capture_bot(ev, queue)
    if loader:
        from plugin_bindings import binding_scope

        for options in (dict(account_records=True, preferences=True), {}, dict(uid_read=False, preferences=True)):
            with binding_scope("reader", "test", True, **options), refused():
                await api.attach_inbound_tracks(bot, ev)
        for key in (dict(KEY, revoked=True), dict(KEY, key_id="other"), dict(KEY, user_id="foreign")):
            with refused():
                api.resolve_http_persona(session_id=sid, key=key, requested="Pilot")
        await denied(lambda: asyncio.create_task(api.attach_inbound_tracks(bot, ev)))
        await denied(lambda: api.run_http_agent_turn(bot=bot, event=ev, wall_clock=10, run_id="none"))
        group = await protocol.build_http_agent_event(
            key=KEY, client_session="a", text="no", images=[], group_id="room",
        )
        await denied(lambda: api.attach_inbound_tracks(api.make_capture_bot(group, queue), group))
        assert not get_history_manager().get_history(ev)

    result = dict(runs=await lifecycle(api, sid, other, loader), persona=await personas(api, ev, other))
    for flag in ("enable", "agent_hooks_enable"):
        assert ai_config.set_config(flag, True)
    seen = []
    done = asyncio.Event()

    @hooks.on_agent_hook(hooks.AgentHookPoint.ON_INBOUND)
    async def inbound(ctx):
        seen.append((ctx.session_id, ctx.query, ctx.create_by, bool(ctx.inbound_link)))
        done.set()

    await api.attach_inbound_tracks(bot, ev)
    await asyncio.wait_for(done.wait(), 3)
    await bot.send("reply")
    assert queue.get_nowait().text == "reply"
    history = get_history_manager().get_history(ev)
    result["history"] = [(r.role, r.content, r.metadata.get("persona_name")) for r in history]
    assert result["history"] == [("user", "hello", None), ("assistant", "reply", "Pilot")]
    assert seen == [(sid, ev.raw_text, "Chat", True)]
    image = await protocol.build_http_agent_event(key=KEY, client_session="b", text="", images=["base64://YQ=="])
    done.clear()
    await api.attach_inbound_tracks(api.make_capture_bot(image, queue), image)
    await asyncio.wait_for(done.wait(), 3)
    row, = get_history_manager().get_history(image)
    assert row.role == "user" and not row.content
    assert row.metadata.get("image_id_list") or row.metadata.get("image_id")
    assert seen[-1] == (other, "", "Chat", True)
    return dict(result, hooks=seen)


async def exercise_http(side, worker):
    if select_side(side, worker):
        return await observe_http(False)

    async with installed("HttpProbe", package=True):
        result = await observe_http(True)
        from gsuid_core.ai_core.http_agent.runtime import make_capture_bot
        from gsuid_core.models import Event

        old = make_capture_bot(Event(), asyncio.Queue())
    denied_call(lambda: old.enqueue_text_delta("stopped generation"))
    return result


async def exercise_http_runs(side, worker):
    if select_side(side, worker):
        return await observe_http_runs(False)
    import game_profile
    from plugin_bindings import binding_scope
    from service_settings import management_scope

    async with installed(game_profile.PACKAGE, package=True):
        from gsuid_core.ai_core.http_agent import protocol
        from gsuid_core.ai_core.http_agent import runtime as api
        from gsuid_core.ai_core.persona.config import persona_config_manager

        sid = protocol.session_id_for_key(KEY, "a")
        denied_call(lambda: persona_config_manager.get_persona_for_session(sid))
        with management_scope(writable=True), binding_scope("reader", "test", True, preferences=True):
            result = await observe_http_runs(True)
            task = asyncio.create_task(asyncio.Event().wait())
            api.register_run(api.ActiveRun("pending", KEY["key_id"], sid, task))
    assert task.cancelled()
    with binding_scope("reader", "test", True, preferences=True), refused():
        api.get_http_persona_override(sid)
    return result
