"""Compare HTTP Agent run cancellation, persona routing and inbound history offline."""

import asyncio
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest import TestCase

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


def probes(script="tests/contracts/ai/ai_http_runs_contract.py"):
    return (("ai_core.http_agent.runtime", script, """
        ActiveRun register_run bind_agent get_run discard_run runs_for_session cancel_run cancel_session_runs
        set_http_persona_override get_http_persona_override clear_http_persona_override PersonaResolveError
        peek_bound_persona resolve_http_persona attach_inbound_tracks
    """),)


raises = TestCase().assertRaises
KEY = dict(bot_id="test", user_id="reader", key_id="example1", user_pm=6, persona="", revoked=False)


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
            from port_errors import Unsupported
            from target_transport import command_reply

            with binding_scope("visitor", "test", True, preferences=True):
                assert api.get_run("one") is None
                with raises(Unsupported):
                    await api.cancel_run(runs[0])
                with raises(Unsupported):
                    api.get_http_persona_override(sid)
                with raises(Unsupported):
                    api.register_run(api.ActiveRun("four", KEY["key_id"], sid.replace("reader", "visitor"),
                                                   runs[0].turn_task))
            with raises(Unsupported):
                api.register_run(runs[0])
            route = dict(actor_id="reader", adapter_id="test", bot_self_id="example1_b",
                         message_id="fixture", conversation_kind="direct")
            with command_reply(route, ordered=False):
                assert api.get_run("three") is runs[2]
                with raises(Unsupported):
                    api.get_run("one")
                with raises(Unsupported):
                    api.discard_run("one")
            saved = runs[0].turn_task
            runs[0].turn_task = runs[2].turn_task
            with raises(Unsupported):
                await api.cancel_run(runs[0])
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
    from gsuid_core.ai_core.persona import PERSONA_PATH, Persona, persona_config_manager as manager
    from gsuid_core.ai_core.session_registry import get_ai_session_registry

    sid = event.session_id
    for name in ("Pilot", "Rose"):
        await Persona.get(name).save_content("Local role")
    assert manager.set_channel_scopes("Rose", private_scope="all")[0]
    registry = get_ai_session_registry()
    assert not api.peek_bound_persona(sid)
    assert api.resolve_http_persona(session_id=sid, key=KEY, requested=None) == "Rose"
    assert api.resolve_http_persona(session_id=sid, key=dict(KEY, persona="Pilot"), requested=None) == "Pilot"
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


async def observe(loader):
    from gsuid_core.ai_core import hooks
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.http_agent import protocol, runtime as api
    from gsuid_core.message_history import get_history_manager

    ev = await protocol.build_http_agent_event(key=KEY, client_session="a", text="  hello  ", images=[])
    sid = ev.session_id
    other = protocol.session_id_for_key(KEY, "b")
    queue = asyncio.Queue()
    bot = api.make_capture_bot(ev, queue)
    if loader:
        from plugin_bindings import binding_scope
        from port_errors import Unsupported

        for options in (dict(account_records=True, preferences=True), {}, dict(uid_read=False, preferences=True)):
            with binding_scope("reader", "test", True, **options), raises(Unsupported):
                await api.attach_inbound_tracks(bot, ev)
        for key in (dict(KEY, revoked=True), dict(KEY, key_id="other"), dict(KEY, user_id="foreign")):
            with raises(Unsupported):
                api.resolve_http_persona(session_id=sid, key=key, requested="Pilot")
        with raises(Unsupported):
            await asyncio.create_task(api.attach_inbound_tracks(bot, ev))
        with raises(Unsupported):
            await api.run_http_agent_turn(bot=bot, event=ev, wall_clock=10, run_id="none")
        group = await protocol.build_http_agent_event(
            key=KEY, client_session="a", text="no", images=[], group_id="room",
        )
        with raises(Unsupported):
            await api.attach_inbound_tracks(api.make_capture_bot(group, queue), group)
        assert not get_history_manager().get_history(ev)

    result = dict(runs=await lifecycle(api, sid, other, loader), persona=await personas(api, ev, other))
    assert ai_config.set_config("enable", True)
    assert ai_config.set_config("agent_hooks_enable", True)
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


async def exercise(side, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    if side == "native":
        sys.path.insert(0, str(root))
        return await observe(False)
    sys.path.insert(0, str(worker))
    import game_profile
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from sayu_compat import install
    from service_settings import management_scope

    data = root / "data"
    install(game_profile.PACKAGE, "", data, runtime_mode="package")
    runtime = PluginRuntime(data)
    runtime.install(root, game_profile.PACKAGE)
    try:
        from gsuid_core.ai_core.http_agent import protocol, runtime as api
        from gsuid_core.ai_core.persona.config import persona_config_manager

        sid = protocol.session_id_for_key(KEY, "a")
        with raises(Unsupported):
            persona_config_manager.get_persona_for_session(sid)
        with management_scope(writable=True), binding_scope("reader", "test", True, preferences=True):
            result = await observe(True)
            task = asyncio.create_task(asyncio.Event().wait())
            api.register_run(api.ActiveRun("pending", KEY["key_id"], sid, task))
    finally:
        await runtime.stop()
    assert task.cancelled()
    with binding_scope("reader", "test", True, preferences=True), raises(Unsupported):
        api.get_http_persona_override(sid)
    return result


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
