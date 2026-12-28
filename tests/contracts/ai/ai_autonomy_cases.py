"""Offline paired checks for the native autonomy tool surface."""

from contextlib import nullcontext
from types import SimpleNamespace


def probes(script="tests/contracts/ai/ai_autonomy_cases.py"):
    return (("ai_core.autonomy.tools", script, (
        "build_command_event run_guarded_command execute_command_hit run_bot_command safe_filename "
        "write_artifact parse_note_scope_header artifact_put send_message_by_ai build_autonomy_tools"
    )),)


async def check_autonomy(loader: bool, sdk: bool):
    from gsuid_core.ai_core.autonomy import tools

    if loader:
        from plugin_bindings import binding_scope
        from port_errors import Unsupported

    observations = []

    async def observe(hit, ev):
        assert ev.user_pm == 6 and ev.command == hit.keyword
        observations.append([ev.user_id, ev.bot_id, ev.group_id, ev.text, ev.user_type, ev.WS_BOT_ID])
        return "observed"

    hits = [
        tools.CommandHit("Garden", "Guide", "prefix", "mint", 6, 6),
        tools.CommandHit("Garden", "Guide", "prefix", "mint admin", 1, 6),
        tools.CommandHit("Garden", "Guide", "prefix", "mint private", 6, 2),
    ]
    args = dict(whitelist=frozenset({"reader"}), persona_name="probe", bot_id="test",
                bot_self_id="fixture", ws_bot_id="offline", hits=hits, executor=observe)

    async def command(text, target="", group=None):
        return await tools.run_guarded_command(text, target_user_id=target, group_id=group, **args)

    data = {}
    with binding_scope("reader", "test", True) if loader else nullcontext():
        data["commands"] = [
            await command(" mint ", group="garden"), await command("mint tea", " reader "),
            await command("mint admin"), await command("mint private"), await command("mint", "foreign"),
            await command(""), await command("missing"),
        ]
        assert len(observations) == 2
        data["events"] = observations
        data["missing"] = await tools.execute_command_hit(hits[0], tools.build_command_event(
            command_text="mint", keyword="mint", user_id="reader", group_id=None, bot_id="test",
            bot_self_id="fixture", ws_bot_id="offline"))
        if loader:
            args["whitelist"] = frozenset({"foreign"})
            try:
                await command("mint", "foreign")
            except Unsupported:
                assert len(observations) == 2
            else:
                raise AssertionError("caller whitelist granted a foreign identity")

    data["notes"] = [
        tools.safe_filename("../笔记-1?"), tools.safe_filename("..."),
        tools.parse_note_scope_header("<!-- gscore-scope: group:g | owner: reader -->\nbody"),
        tools.parse_note_scope_header("body\n<!-- gscore-scope: group:g -->"),
        tools.write_artifact("example", "字" * 12000, persona_name="probe"),
        await tools.artifact_put(None, summary="empty", payload=" "),
    ]
    assert tools.get_active_guard() is None
    data["outside"] = [await tools.run_bot_command(None, "mint"), await tools.send_message_by_ai(None, "hello")]
    state = tools.GuardState("probe", frozenset({"reader"}), {}, "test", "fixture", "offline")
    token = tools.bind_guard(state)
    try:
        state.allowed_users["reader"] = SimpleNamespace(private_scope_allowed=False, allow_private_push=False)
        data["denials"] = [
            await tools.run_bot_command(None, "mint", "foreign"),
            await tools.send_message_by_ai(None, " "),
            await tools.send_message_by_ai(None, "test", group_id="other"),
            await tools.send_message_by_ai(None, "test", user_id="foreign"),
            await tools.send_message_by_ai(None, "test"),
        ]
        state.allowed_users["reader"].private_scope_allowed = True
        data["denials"].append(await tools.send_message_by_ai(None, "test", user_id="reader"))
        if loader:
            state.allowed_users["reader"].allow_private_push = True
            for operation in (lambda: tools.artifact_put(None, "note", "text"),
                              lambda: tools.send_message_by_ai(None, "test", user_id="reader")):
                try:
                    await operation()
                except Unsupported:
                    continue
                raise AssertionError("unauthorized autonomy operation")
    finally:
        tools.reset_guard(token)
    assert tools.get_active_guard() is None
    if sdk:
        from pydantic_ai.tools import Tool

        mounted = tools.build_autonomy_tools()
        assert all(isinstance(t, Tool) and tools.autonomy_tool_allowed(t.name) for t in mounted)
        assert mounted[3].function is tools.send_message_by_ai
        data["tools"] = [item.name for item in mounted[:4]]
    elif loader:
        try:
            tools.build_autonomy_tools()
        except Unsupported:
            pass
        else:
            raise AssertionError("tool assembly without SDK")
    return data
