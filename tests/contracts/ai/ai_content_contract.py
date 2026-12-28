"""Exercise native and built local AI content adapters in separate offline processes."""

import base64
import re
import sys
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from contracts.ai.ai_media_contract import ReplySink, command, denied, image_receipt
from contracts.ai.ai_multimodal_contract import artifact_workspace
from contracts.support.native_contract import offline


@dataclass
class Call:
    deps: object
    tool_call_id: str = "fixture"
    messages: tuple = ()


def event(actor="123"):
    from gsuid_core.models import Event

    return Event(user_id=actor, bot_id="test", bot_self_id="456", user_type="direct", msg_id="msg")


def settings(runtime):
    if not runtime:
        return nullcontext()
    from service_settings import management_scope

    return management_scope(writable=True)


async def utilities(runtime):
    from gsuid_core.ai_core import delivery, utils

    assert utils.send_chat_result is delivery.send_chat_result
    report = {"exports": list(utils.__all__), "markers": sorted(utils.SILENCE_MARKERS),
              "pause": [delivery.bubble_pause(n) for n in (1, 7, 70)]}
    parse = utils.extract_json_from_text
    report["parsed"] = [parse('好的 {"x": [1,"}"]} 结束'), parse("~~~ \n[2,3]"),
                        parse('```json\n{"x": 2}\n```')]
    for raw in ("", "<SILENCE>", "执行出错: fixture"):
        try:
            parse(raw)
        except ValueError as exc:
            report["parsed"].append(str(exc))
        else:
            raise AssertionError(raw)
    try:
        report["repair"] = parse("{'a':3,}")
    except ValueError as exc:
        assert runtime and type(exc).__name__ == "Unsupported" and "json_repair" in str(exc)
        report["repair"] = "sdk unavailable"
    report["sanitize"] = [utils.sanitize_error_for_user(s) for s in ("hello", "执行出错: fixture")]
    ev = event()
    payload, flags = await utils.prepare_media_payload([(1, ev)], "hello")
    report["payload"] = [payload, flags.any_hit]
    sink = ReplySink()
    with command(ev, sink, runtime) as bot:
        sent = report["sent"] = []
        for text in ("", "<SILENCE>", "！**好**。", "执行出错: fixture"):
            sent.append(await utils.send_chat_result(
                bot, text, ev=ev, extra_metadata={"origin": "fixture"}, ooc_check=False, at_user_id=None))
        sent.append(await delivery.send_chat_result(bot, "收到", ev=ev, at_user_id=ev.user_id))
        for text in ("第一句\n第二句", "一段\n\n二段", f"收到 <@{ev.user_id}>。", "讲解<br>结束"):
            sent.append(await delivery.send_chat_result(bot, text, ev=ev))
        if runtime:
            from target_transport import UnsupportedMessage

            try:
                await utils.send_chat_result(bot, "no", ev=event("789"))
            except UnsupportedMessage:
                pass
            else:
                raise AssertionError("wrong command sender accepted")
            await denied(utils.send_chat_result(bot, "no", ev=ev, at_user_id="789"))
            await denied(utils.send_chat_result(bot, "no\n\n<@100000002> second", ev=ev))
            await denied(utils.send_chat_result(bot, "no", ev=ev, _reply_target=(1, "other")))
    if runtime:
        await denied(utils.send_chat_result(bot, "no", ev=ev))
    assert len(sink.frames) == 8
    assert sink.frames[4][0] == [["text", "一段"]] and sink.frames[5][0] == [["text", "二段"]]
    assert sink.frames[6][0][-1] == ["at", ev.user_id]
    assert sink.frames[7][0] == [["text", "讲解\n结束"]]
    report["frames"] = sink.frames
    return report


async def settlement():
    from types import SimpleNamespace

    from gsuid_core.ai_core.agent_run.state import RunOnceState
    from gsuid_core.ai_core.control.policy_ring import (
        SettleRingInput,
        run_settle_policy_ring,
    )
    from gsuid_core.ai_core.delivery_present import _split_speech_and_artifacts

    async def unexpected():
        raise AssertionError("a direct reply must not be delivered twice")

    state = RunOnceState(
        user_message="请查收", bot=None, ev=event(), rag_context=None, tools=[], return_mode="send",
        output_type=None, intent=None, has_active_task=False, budget_gate=False,
        suppress_intermediate_text=False, fake_done_retry=False, turn_graph=None, is_framework_injection=False,
    )
    state.run_extra["direct_user_sent"] = True
    host = SimpleNamespace(create_by="Chat", sent_texts=["已发送"])
    result = await run_settle_policy_ring(host, SettleRingInput(state, "又一次回复", "又一次回复", unexpected))
    assert result.replacement_visible and result.result_msg == "<SILENCE>"
    assert state.silence_reason == "already_sent_by_tool"
    return [asdict(result), state.silence_reason, _split_speech_and_artifacts(
        '结果如下。<report title="整理">项目 | 数量\n--- | ---\n第一项 | 2</report>'
    )]


async def outputs(runtime, ctx, blank):
    from gsuid_core.ai_core import buildin_tools as tools
    from gsuid_core.ai_core.planning import handle_resolver as resolver
    from gsuid_core.ai_core.planning import tool_output_tools as output
    from gsuid_core.ai_core.planning.models import AIAgentArtifact, AIAgentTask
    from gsuid_core.ai_core.planning.tool_output_store import (
        AIToolOutputRecord as Record,
    )
    from gsuid_core.utils.resource_manager import RM

    assert tools.read_handle is output.read_handle and tools.list_persisted_outputs is output.list_persisted_outputs
    read = tools.read_handle
    report = [await read(ctx), await tools.list_persisted_outputs(blank),
              await output.grep_persisted_outputs(blank, " "), resolver.joined_kbdoc([(1, "one"), (2, "two")])]
    async with artifact_workspace(runtime) as folder:
        if not runtime:
            from gsuid_core.utils.database import base_models as db
            async with db.engine.begin() as conn:
                await conn.run_sync(Record.__table__.create)
                await conn.run_sync(AIAgentTask.__table__.create)
        folder.mkdir(parents=True)
        path = folder / "note.md"
        path.write_text("from file\ncontinued", encoding="utf8")
        date = "2024-02-03"

        def make(hid, **kw):
            return Record(id=hid, root_task_id="root", task_id="task", session_id="client",
                          owner_user_id="123", scope_key="", tool_name="lookup", summary="summary " + hid,
                          content_hash=hid, date_str=date,
                          created_at=datetime(2024, 2, 3, 8 if hid == "to_local" else 9), **kw)

        await Record.batch_insert_data([
            make("to_local", payload_inline="one\ntwo\nthree"), make("sa_saved", payload_path=str(path)),
        ])
        assert (await Record.get_by_id("sa_saved")).summary == "summary sa_saved"
        assert (await Record.get_by_hash("to_local", tool_name="lookup")).id == "to_local"
        assert [r.id for r in await Record.search(keyword="saved")] == ["sa_saved"]
        assert len(await Record.list_recent(session_id="client")) == 2
        hid = RM.register(b"image")
        resolved = await resolver.resolve_handle("to_local")
        assert isinstance(resolved, resolver.ResolvedHandle)
        report.extend([
            [resolver.handle_kind_of(h) for h in ("to_local", "res_id", "dlg_m", "kb_plugin:abc", "other")],
            resolver.format_resolved(resolved, offset=1, limit=3),
            await read(ctx, "to_local", offset=2, limit=5),
            await read(ctx, "sa_saved", query="file"), await read(ctx, "sa_saved", query="absent"),
            await read(ctx, "to_local", handle_ids=["to_missing", "kb_plugin:missing"]),
            (await read(ctx, hid)).replace(hid, "<image>"),
            await tools.list_persisted_outputs(ctx, session_id="client", task_id="task"),
            await tools.list_persisted_outputs(ctx, session_id="absent"),
            await output.grep_persisted_outputs(ctx, "continued", days=36500),
        ])
        assert "continued" in report[-1]
        art = AIAgentArtifact(root_task_id="root", task_id="task", mime="text/plain", payload_inline="sample")
        await AIAgentArtifact.batch_insert_data([art])
        report.append((await tools.read_image(ctx, art.id)).replace(art.id, "<artifact>"))
        report.append((await read(ctx, art.id)).replace(art.id, "<artifact>"))
        file = AIAgentArtifact(root_task_id="root", task_id="task", mime="text/plain", payload_path=str(path))
        await AIAgentArtifact.batch_insert_data([file])
        report.append((await tools.read_image(ctx, "link://" + file.id)).replace(file.id, "<file>"))
        assert "continued" in report[-1]
        if runtime:
            from gsuid_core.ai_core.models import ToolContext

            await denied(read(Call(ToolContext(ev=event("789"))), "to_local"))
            await denied(tools.read_image(Call(ToolContext(ev=event("789"))), "link://" + file.id))
            await denied(read(Call(ToolContext(ev=event("789"))), "kb_kbdoc:doc"))
            await denied(Record.batch_insert_data([make("to_bad", payload_path=str(folder.parent / "bad"))]))
            foreign = make("to_foreign")
            foreign.owner_user_id = "789"
            await denied(Record.batch_insert_data([foreign]))
            with command(ctx.deps.ev, ReplySink(), runtime):
                assert await Record.get_by_id("to_local") is None
    if runtime:
        from plugin_bindings import binding_scope

        await denied(read(ctx, "to_local"))
        with binding_scope("789", "test", True):
            assert await Record.get_by_id("to_local") is None
            assert await Record.list_recent() == []
    return report


def make_image():
    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (480, 320), "#59568c").save(buf, format="PNG")
    return buf.getvalue()


async def images(runtime, ctx, blank):
    from gsuid_core.ai_core import buildin_tools as tools
    from gsuid_core.ai_core.buildin_tools import image_finder as finder
    from gsuid_core.ai_core.buildin_tools import image_reader as reader
    from gsuid_core.ai_core.buildin_tools import video_reader as video
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.configs.provider_config_manager import get_provider_config
    from gsuid_core.utils.resource_manager import RM

    assert tools.read_image is reader.read_image and tools.read_video is video.read_video
    png = make_image()
    normalized = finder.normalize_image(png)
    assert finder.normalize_image(b"bad") is None
    url = "https://fixture.invalid/synthetic.png"
    sample = finder.FoundImage("img_test", 480, 320, "fixture", "offline")
    found = [("red", [sample]), ("blue", [])]
    candidate = finder.remote_image_candidate(url, "<em>fixture</em>", 480, 320, "test")
    assert isinstance(candidate, finder.ImageCandidate)
    report = {"parse": [
        image_receipt(normalized["data"]), asdict(candidate),
        [asdict(c) for c in finder.parse_so360_payload('{"list":[{"thumb":"' + url + '"}]}', 2)],
        finder.plugin_image_matches("test", "sample test"), finder.size_acceptable(800, 30),
        finder.format_found(found), finder.format_found_for_chat(found),
        reader.wants_self_visual("是你吗"), reader.wants_self_visual("local"),
        reader.visible_when_read_image(ctx),
    ]}
    incoming = await tools.get_user_avatar(ctx)
    handle = re.search("img_[0-9a-f]+", incoming)[0]
    report["avatar"] = [
        await tools.get_user_avatar(blank), await tools.get_user_avatar(ctx, "other"), incoming.replace(handle, "id"),
        image_receipt(await RM.get(handle)),
    ]
    report["read"] = [
        await tools.read_image(ctx, ref) for ref in ("", "img_missing", "foo.txt", "base64://QUJD")
    ]
    report["video"] = [
        await tools.read_video(ctx, "vid_missing"),
        [video.sniff_video_mime(d) for d in (b"", b"1234ftypqt  ", b"FLV", b"1234ftypisom", b"\x1aE\xdf\xa3")],
        await video.resolve_video_bytes(""), await video.resolve_video_bytes("vid_missing"),
    ]
    raw, detail = await video.resolve_video_bytes("base64://RkxW")
    assert raw == b"FLV" and detail is None
    report["finder"] = [await tools.find_images(ctx, []), await tools.search_web_images(ctx, [" "])]
    with settings(runtime):
        assert ai_config.set_config("render_image_sources", [])
        assert ai_config.set_config("render_embed_images", True)
        report["finder"].extend([await finder.search_and_verify_images(["local"]), await tools.find_images(ctx, ["local"]),
                                 await tools.search_web_images(ctx, ["local"])])
        assert ai_config.set_config("render_embed_images", False)
        report["finder"].append(await tools.find_images(ctx, ["local"]))
        provider = get_provider_config("openai", "fixture")
        assert provider.set_config("model_support", ["text", "image"])
        assert ai_config.set_config("high_level_provider_config_name", "openai++fixture")
    ctx.deps.extra["read_image_ids"] = set()
    rid = RM.register(png)
    try:
        direct = await tools.read_image(ctx, rid)
    except ValueError as exc:
        assert runtime and type(exc).__name__ == "Unsupported" and "PydanticAI" in str(exc)
        report["direct"] = "sdk unavailable"
    else:
        assert rid in ctx.deps.extra["read_image_ids"]
        report["direct"] = [direct.return_value.replace(rid, "<image>"), [
            [type(p).__name__, sha256((p.url if hasattr(p, "url") else p.data_uri).encode()).hexdigest()]
            for p in direct.content
        ]]
    if runtime:
        with settings(runtime):
            assert ai_config.set_config("render_image_sources", ["360"])
        await denied(tools.search_web_images(ctx, ["blocked"]))
        await denied(tools.get_user_avatar(ctx, "777"))
        await denied(tools.read_image(ctx, url))
        await denied(tools.read_image(ctx, RM.register(url)))
        await denied(tools.read_video(Call(type(ctx.deps)(parent_session_id="unbound")), "vid"))
        await denied(video.resolve_video_bytes(url))
        ctx.deps.extra["disable_direct_image_injection"] = True
        await denied(tools.read_image(ctx, "base64://" + base64.b64encode(png).decode()))
    return report


async def check_content(runtime):
    from gsuid_core.ai_core import buildin_tools as tools
    from gsuid_core.ai_core.cognition.hub import attach_article_to_hub
    from gsuid_core.ai_core.models import ToolContext

    ctx, blank = Call(ToolContext(ev=event())), Call(ToolContext())
    report = await utilities(runtime)
    report["settlement"] = await settlement()
    report["outputs"] = await outputs(runtime, ctx, blank)
    report["article"] = [await tools.attach_article(ctx, "title", "", "body"),
                         await attach_article_to_hub(node_query="q", title="title", content="")]
    if runtime:
        await denied(tools.attach_article(ctx, "q", "title", "body"))
    report.update(await images(runtime, ctx, blank))
    return report


def probes(script="tests/contracts/ai/ai_content_contract.py"):
    return (
        ("ai_core.utils", script, (
            "SILENCE_MARKERS extract_json_from_text send_chat_result prepare_media_payload sanitize_error_for_user"
        )),
        ("ai_core.delivery", script, (
            "send_chat_result bubble_pause _parse_at_segments _strip_redundant_bare_at _ensure_at_trailing_space"
        )),
        ("ai_core.delivery_present", script, (
            "_normalize_html_linebreaks _strip_persona_markdown _split_speech_and_artifacts"
        )),
        ("ai_core.control.policy_ring", script, "SettleRingInput SettleRingOutcome run_settle_policy_ring"),
        ("ai_core.planning.handle_resolver", script, (
            "ResolvedHandle handle_kind_of resolve_handle format_resolved joined_kbdoc"
        )),
        ("ai_core.planning.tool_output_store", script, (
            "AIToolOutputRecord AIToolOutputRecord.get_by_id AIToolOutputRecord.get_by_hash "
            "AIToolOutputRecord.list_recent AIToolOutputRecord.search"
        )),
        ("ai_core.planning.tool_output_tools", script, "read_handle list_persisted_outputs grep_persisted_outputs"),
        ("ai_core.cognition.hub", script, "attach_article_to_hub"),
        ("ai_core.buildin_tools.cognition_write", script, "attach_article"),
        ("ai_core.buildin_tools.avatar_tools", script, "get_user_avatar"),
        ("ai_core.buildin_tools.image_finder", script, (
            "ImageCandidate FoundImage remote_image_candidate size_acceptable parse_so360_payload "
            "normalize_image plugin_image_matches format_found format_found_for_chat "
            "search_and_verify_images find_images search_web_images"
        )),
        ("ai_core.buildin_tools.image_reader", script, "wants_self_visual visible_when_read_image read_image"),
        ("ai_core.buildin_tools.video_reader", script, "sniff_video_mime resolve_video_bytes read_video"),
    )


OPTIONAL_DEPENDENCIES = {
    "direct": ("pydantic_ai", "sdk unavailable"),
    "repair": ("json_repair", "sdk unavailable"),
}


async def exercise(side, worker):
    sys.addaudithook(offline)

    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
        return await check_content(None)
    sys.path.insert(0, str(worker))
    import sayu_compat
    from plugin_runtime import PluginRuntime

    data, source = Path.cwd() / "data", Path.cwd() / "plugins"
    (source / "ContentProbe").mkdir(parents=True)
    (source / "ContentProbe/__init__.py").touch()
    sayu_compat.install("ContentProbe", "", data, source_root=source)
    runtime = PluginRuntime(data)
    runtime.install(source, "ContentProbe")
    try:
        return await check_content(runtime)
    finally:
        await runtime.stop()
