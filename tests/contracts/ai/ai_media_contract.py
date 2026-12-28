"""Exercise native and built local AI media tools in separate offline processes."""

import asyncio
import base64
import sys
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from contracts.support.native_contract import offline


class FixedDate(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2024, 3, 17, 10, 23, tzinfo=tz)


def image_receipt(data):
    from PIL import Image

    assert isinstance(data, bytes), repr(data)[:100]
    with Image.open(BytesIO(data)) as im:
        assert im.width and im.height
        return [im.format, *im.size, sha256(im.convert("RGBA").tobytes()).hexdigest()]


class ReplySink:
    def __init__(self):
        self.frames = []

    def record(self, original, delivered, metadata, **kwargs):
        frame = []
        for item in original if isinstance(original, list) else [original]:
            if item.type == "image":
                assert item.data.startswith("base64://")
                frame.append(image_receipt(base64.b64decode(item.data[9:], validate=True)))
            else:
                frame.append([item.type, item.data])
        self.frames.append([frame, metadata])

    async def send(self, message, *, extra_metadata):
        self.record(message, None, extra_metadata)


@contextmanager
def command(ev, sink, loader, *, expect_output=None):
    if not loader:
        yield sink
        return
    from gsuid_core.bot import Bot
    from target_transport import command_reply

    event = dict(conversation_kind="direct", actor_id=ev.user_id, adapter_id=ev.bot_id,
                 bot_self_id=ev.bot_self_id, message_id=ev.msg_id)
    with command_reply(event, ordered=True) as route:
        bot = Bot(None, ev)
        bot._reply_route = route
        bot._dispatched = True
        bot._record_reply = sink.record
        yield bot
        if expect_output is None:
            assert len(route.frames) == len(sink.frames)
            return
        expected = [["text"], ["image"], ["image"]] if expect_output else []
        assert [[list(part)[0] for part in frame] for frame in route.frames] == expected


async def denied(awaitable):
    from port_errors import Unsupported

    try:
        await awaitable
    except Unsupported:
        return
    raise AssertionError("an unsupported operation appeared to succeed")


async def check_media(runtime):
    from gsuid_core.ai_core import buildin_tools as tools
    from gsuid_core.ai_core.buildin_tools import html_render_tools as html
    from gsuid_core.ai_core.buildin_tools import message_sender as sender
    from gsuid_core.ai_core.inbox.turn import InboxTurn, bind_turn, reset_turn
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.models import Event
    from gsuid_core.utils.resource_manager import RM
    from PIL import Image

    html.datetime = SimpleNamespace(datetime=FixedDate)
    assert tools.render_card is html.render_card and tools.send_message_by_ai is sender.send_message_by_ai

    def event(**overrides):
        return Event(**dict(dict(user_id="123", bot_id="test", bot_self_id="456",
                                 user_type="direct", msg_id="msg"), **overrides))

    ev = event()
    deps = ToolContext(ev=ev)
    ctx = SimpleNamespace(deps=deps, tool_call_id="test")
    render, card, markdown = tools.render_html_to_image, tools.render_card, tools.render_markdown_to_image
    send = tools.send_message_by_ai
    report = {"empty": [
        await render(ctx, " "), await markdown(ctx, "t", " "), await card(ctx, "metrics", "", "{}"),
        await card(ctx, "unknown", "t", "{}"), await card(ctx, "metrics", "t", "[]"),
        await render(ctx, '<div class="gs-page layout-gallery">No resources</div>'),
        await render(ctx, "<p>{{chart_00000000}}</p>"),
        await tools.search_image(ctx, "sky", "MediaProbe", 3, 0.7),
        await tools.search_meme(ev, "sky"), await tools.collect_meme(ev), await send(ctx, "hi"),
    ]}
    sample = Image.new("RGB", (14, 8), "#cf3d42")
    rid = RM.register(sample)
    report["html"] = image_receipt(await render(ctx, f'<h1>Welcome</h1><img src="{rid}">', max_width=320))
    report["markdown"] = image_receipt(await markdown(ctx, "Fixture", "**Local**\n\n- 一\n- 二", max_width=320))
    report["jpeg"] = image_receipt(await render(ctx, "<table><tr><td>A</td><td>B</td></tr></table>", "jpeg", 320))
    payload = '{"metrics":[["count","32","+2"],["speed","4","-1"]]}'
    report["card"] = image_receipt(await card(ctx, "metrics", "Summary", payload, "Fixture"))
    deps.ev = event(user_type="group", group_id="group")
    report["group"] = image_receipt(await render(ctx, "<p>alice@example.invalid</p>", max_width=320))
    deps.ev = ev
    sink = ReplySink()
    with command(ev, sink, runtime is not None, expect_output=True) as bot:
        deps.bot = bot
        deps.allow_user_outbound = False
        report["blocked"] = await send(ctx, "no outbound")
        report["agent"] = image_receipt(await card(ctx, "summary", "Output", "{}"))
        assert not sink.frames
        deps.allow_user_outbound = True
        deps.extra.update(turn_id="local", speech_policy="status_ok")
        report["guards"] = [await send(ctx), await send(ctx, "ok"), await send(ctx, image_id="dlg_test")]
        deps.extra.pop("speech_policy")
        report["guards"] += [await send(ctx, image_ids=["img_missing"]), await send(ctx, "主人好")]
        token = bind_turn(InboxTurn(ev.session_id, "", (), 0, 0, superseded=True))
        try:
            report["guards"].append(await send(ctx, "已替代"))
        finally:
            reset_turn(token)
        assert not sink.frames
        deps.extra.update(run_sent_texts=set(), run_sent_order=[], delivery_image_ids=[rid], delivery_has_image=True)
        report["sent"] = [
            await send(ctx, "**收到**。"), await send(ctx, image_ids=f'["{rid}"]', image_id=rid, file_ids=rid),
            await send(ctx, "节流"),
            await card(ctx, "summary", "Output", "{}"), await card(ctx, "summary", "Duplicate", "{}"),
        ]
        assert len(sink.frames) == 3, report["sent"]
        report["frames"] = sink.frames
        assert deps.extra["thread_handles"] == [rid]
        report["ledger"] = {key: (sorted(value) if isinstance(value, set) else value)
                            for key, value in deps.extra.items() if key != "thread_handles"}
        sender.clear_turn_send_throttle(ev.session_id, "local")
        if runtime:
            await denied(send(ctx, "out", user_id="456"))
            await denied(send(ctx, "**收到**。"))
            await denied(send(ctx, image_id="https://example.invalid/img.png"))
            await denied(send(ctx, image_id="res_foreign"))
            await denied(send(ctx, file_ids="file_foreign"))
            await denied(send(ctx, "complex\n\nreply"))
            deps.extra["delivery_wake"] = True
            await denied(send(ctx, "wake"))
            deps.extra.pop("delivery_wake")
            deps.parent_session_id = "other"
            await denied(send(ctx, "session"))
            deps.parent_session_id = None
            assert len(sink.frames) == 3
    if runtime:
        await check_boundaries(runtime, tools, ctx, rid, sink)
    return report


async def check_boundaries(runtime, tools, ctx, rid, sink):
    from gsuid_core.ai_core.buildin_tools import message_sender as sender
    from gsuid_core.ai_core.persona.config import persona_config_manager
    from gsuid_core.ai_core.persona.persona import Persona
    from gsuid_core.ai_core.planning.runtime import (
        PlanRunContext,
        bind_plan_context,
        reset_plan_context,
    )
    from gsuid_core.utils.resource_manager import RM
    from service_settings import management_scope

    deps = ctx.deps
    await denied(sender.send_message_by_ai(ctx, "closed"))
    deps.bot = sink
    await denied(sender.send_message_by_ai(ctx, "unbound"))
    deps.bot = None
    for src in ("file:///outside", "https://example.invalid/a.png", "icon:set/test", "res_other"):
        await denied(tools.render_html_to_image(ctx, f'<img src="{src}">'))
    remote_id = RM.register("https://example.invalid/image.png")
    await denied(tools.render_html_to_image(ctx, f'<img src="{remote_id}">'))
    await denied(tools.render_markdown_to_image(ctx, "Test", "![remote](https://example.invalid/a.png)"))
    token = bind_plan_context(PlanRunContext("task"))
    try:
        await denied(tools.render_card(ctx, "summary", "Task", "{}"))
    finally:
        reset_plan_context(token)
    deps.ev.image_id_list = [rid]
    await denied(tools.collect_meme(deps.ev))
    with management_scope(writable=True):
        await Persona("Private").save_content("Synthetic")
        config = persona_config_manager.get_config("Private")
        config.set_config("private_scope", "all")
        config.set_config("allow_meme_reply", True)
    assert persona_config_manager.get_persona_for_session(deps.ev.session_id) == "Private"
    await denied(tools.search_meme(deps.ev, "synthetic"))
    assert len(sink.frames) == 3
    original = sender.filter_outbound_media_safety
    entered, resume = asyncio.Event(), asyncio.Event()

    async def reject(ev, parts, ids):
        return [], []

    async def suspend(ev, parts, ids):
        entered.set()
        await resume.wait()
        return parts, ids

    async def send_with_filter():
        with command(deps.ev, sink, True, expect_output=False) as bot:
            deps.bot = bot
            await denied(sender.send_message_by_ai(ctx, image_id=rid))

    try:
        sender.filter_outbound_media_safety = reject
        await send_with_filter()
        sender.filter_outbound_media_safety = suspend
        pending = asyncio.create_task(send_with_filter())
        try:
            await asyncio.wait_for(entered.wait(), timeout=3)
            await runtime.stop()
        finally:
            resume.set()
            await pending
    finally:
        sender.filter_outbound_media_safety = original
    assert len(sink.frames) == 3
    await asyncio.gather(
        denied(tools.search_image(ctx, "stale")), denied(tools.render_html_to_image(ctx, "stale")),
        denied(tools.search_meme(deps.ev, "stale")), denied(sender.send_message_by_ai(ctx, "stale")),
    )


def check_history():
    from importlib.util import find_spec

    from gsuid_core.ai_core.agent_run.support import prune_stale_chat_images as prune

    if find_spec("pydantic_ai") is None:
        from port_errors import Unsupported

        try:
            prune([])
        except Unsupported:
            return
        raise AssertionError("missing history SDK was not reported")

    from pydantic_ai.messages import (
        BinaryContent,
        ImageUrl,
        ModelRequest,
        UserPromptPart,
    )

    image = BinaryContent(data=b"test", media_type="image/png")
    audio = BinaryContent(data=b"sound", media_type="audio/wav")
    older = UserPromptPart(content=[image, audio, ImageUrl(url="data:image/png;base64,AA==")])
    recent = UserPromptPart(content=[image, image])
    notice = UserPromptPart(content="[框架·任务完成] done")
    history = [ModelRequest(parts=[part]) for part in (older, recent, notice)]
    initial = older.content
    assert prune(history) == 0 and older.content is initial
    recent.content.append(image)
    assert prune(history) == 2 and older.content == ["[前轮图片已省略，如需复查请调 read_image]", audio]
    assert recent.content == [image] * 3
    assert prune(history, max_inline_images=0, immediate_prune_image_threshold=2) == 3
    assert prune(history) == 0


async def exercise(side, worker):
    sys.addaudithook(offline)

    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
        check_history()
        return await check_media(None)
    sys.path.insert(0, str(worker))
    import sayu_compat
    from plugin_runtime import PluginRuntime

    data, source = Path.cwd() / "data", Path.cwd() / "plugins"
    (source / "MediaProbe").mkdir(parents=True)
    (source / "MediaProbe/__init__.py").touch()
    sayu_compat.install("MediaProbe", "", data, source_root=source)
    runtime = PluginRuntime(data)
    runtime.install(source, "MediaProbe")
    check_history()
    return await check_media(runtime)
