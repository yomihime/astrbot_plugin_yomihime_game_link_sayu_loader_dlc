"""One plugin loaded unchanged by both GsServer implementations."""

from dataclasses import asdict
from hashlib import sha256
from io import BytesIO
from inspect import signature, unwrap
import json
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

from PIL import Image

from gsuid_core import handler, sv, webconsole
from gsuid_core.ai_core import entity_index, hooks, kits, register, tool_health
from gsuid_core.ai_core.kits import compose
from gsuid_core.ai_core.configs.ai_config import AI_CONFIG, ai_config
from gsuid_core.ai_core.models import ManualKnowledgeBase, ToolContext
from gsuid_core.ai_core.rag import base, embedding, embedding_registry
from gsuid_core.ai_core.rag.embedding import EmbeddingModality, EmbeddingProvider
from gsuid_core.ai_core.schema_brief import make_schema_brief
from gsuid_core.bot import Bot
from gsuid_core.data_store import get_res_path
from gsuid_core.models import Event, Message, MessageReceive
from gsuid_core.plugin_registry import plugin_registry
from gsuid_core.utils import html_render as html
from gsuid_core.utils.cooldown import CooldownTracker
from gsuid_core.utils.image import image_io, image_tools
from gsuid_core.utils.resource_manager import RM, ResourceManager
from gsuid_core.utils import zip_safe
from gsuid_core.utils.colortext.color import Color, check_if_color
from gsuid_core.utils.colortext.ColorText import ColorText, ColorTextGroup, TextBuffer, split_ctg, split_ep
from gsuid_core.utils.fonts.fonts import FONT_ORIGIN_PATH
from gsuid_core.utils.html_render import im_templates, mermaid_ink, table_rewrite
from gsuid_core.utils.plugins_update import git_mirror as mirror
from gsuid_core.webconsole import GsAdminModel, PageSchema, mount_app, site

NAME = "SurfaceFixture"
SOURCE = Path(__file__).resolve().parent
owner = sv.Plugins(NAME, prefix=["sample"], force_prefix=["fixed"])
service = sv.SV("surface")


async def account_api():
    from gsuid_core.utils.api.mys.account_request import AccountMysApi
    from gsuid_core.utils.api.mys.pass_request import PassMysApi
    from gsuid_core.utils.api.mys.base_request import BaseMysApi
    from gsuid_core.utils.api.mys import pass_request, sign_request
    from gsuid_core.utils.database.models import GsUser
    from gsuid_core.utils.api.mys_api import mys_api

    assert issubclass(AccountMysApi, PassMysApi) and issubclass(PassMysApi, BaseMysApi)
    assert pass_request.BaseMysApi is BaseMysApi
    assert sign_request.GsUser is GsUser
    assert isinstance(mys_api, AccountMysApi)
    names = ("get_upass_link", "get_bbs_upass_link", "get_header_and_vl",
             "create_qrcode_url", "create_hyp_qrcode_url", "check_qrcode", "check_hyp_qrcode")
    signatures = {key: str(signature(getattr(mys_api, key))) for key in names}
    assert await mys_api._upass({}) == ""
    assert await mys_api._pass("test", "fixture", {}) == (None, "fixture")
    values = [
        {}, {"data": 1}, {"data": {"token": {"token": 123}, "user_info": {"mid": 5}}},
        {"data": {"token": {"token": "sample"}, "user_info": {"mid": "alias", "aid": "example"}}},
    ]
    return [signatures, [mys_api._extract_exchange_token(value) for value in values]]


async def resources():
    base = get_res_path(NAME) / "stage"
    target = base / "archive.zip"
    out = base / "unpacked"
    payload = BytesIO()
    with ZipFile(payload, "w") as archive:
        archive.writestr("root/language.txt", "语音")
        archive.writestr("__MACOSX/ignored", "extra")
        archive.writestr("root/.git/config", "extra")
        archive.writestr("other/Thumbs.db", "extra")

    class Reader:
        async def read(self, size):
            return payload.read(size)

    payload.seek(0)
    size = await zip_safe.stream_to_file(Reader(), target, chunk_size=43)
    assert size == len(payload.getvalue())
    assert target.read_bytes() == payload.getvalue()
    errors = []
    for limits in (dict(max_members=1), dict(max_total_bytes=5)):
        try:
            zip_safe.extract_zip_safe(target, out, **limits)
        except zip_safe.UnsafeArchiveError as exc:
            errors.append(str(exc))
    assert len(errors) == 2 and not (out / "root/language.txt").exists()
    zip_safe.extract_zip_safe(target, out)
    root = zip_safe.single_root(out)
    assert root == out / "root" and sorted(p.name for p in root.iterdir()) == ["language.txt"]
    value = (root / "language.txt").read_text("utf8")
    with ZipFile(target, "w") as archive:
        archive.writestr("partial", "uncommitted")
        archive.writestr("../outside", "refused")
    try:
        zip_safe.extract_zip_safe(target, out)
    except zip_safe.UnsafeArchiveError as exc:
        errors.append(str(exc))
    assert len(errors) == 3 and not (out / "partial").exists() and not (base / "outside").exists()
    payload.seek(0)
    try:
        await zip_safe.stream_to_file(Reader(), target, max_bytes=24, chunk_size=8)
    except zip_safe.UnsafeArchiveError as exc:
        errors.append(str(exc))
    assert len(errors) == 4
    zip_safe.remove_tree(base)
    assert not base.exists()
    return [value, errors]


async def colors():
    color = Color("#2d505a")
    assert not check_if_color("invalid color")
    line = ColorText("多色文字", color)
    group = ColorTextGroup([line])
    group.append("abc")
    a, tail = split_ep(line, 2, 1)
    line << "silver"
    return [color.to.rgb, color.to.hex, color.to.hsv, repr(a), repr(tail),
            repr(line), group.len, TextBuffer(group, 10).free_size, repr(split_ctg(group, 2))]


@service._on(type="command", keyword=("check", "probe"), block=True, to_ai="Query status")
async def query(bot, event):
    return event.user_id


@service.on_fullmatch("media", prefix=False)
async def media_reply(bot, event):
    from gsuid_core.utils.message import send_diff_msg

    await send_diff_msg(bot, 2, {1: "unused", 2: (await RM.get(event.image_id)).decode()})


@service.on_file("txt")
async def receive_attachments(bot, event):
    from base64 import b64decode

    assert event.file_type == "base64" and event.command == "txt"
    assert event.user_pm == 6 and event.raw_text == "inspect"
    assert [part.type for part in event.content] == ["text", "image", "record", "image", "file"]
    images = await image_tools.change_ev_image_to_bytes(event.image_list)
    assert await image_tools.change_ev_image_to_bytes(event.image) == images[-1]
    assert [await RM.get(rid) for rid in event.image_id_list] == images
    assert [RM.peek(rid) for rid in event.image_id_list] == event.image_list
    sizes = [Image.open(BytesIO(data)).size for data in images]
    assert sizes == [(1, 2), (3, 1)]
    assert RM.get_raw(event.audio_id) == event.content[2].data
    assert await RM.get(event.audio_id) == b"sound"
    file_id = RM.register_file(event.content[-1].data)
    assert RM.peek(file_id) == event.file_name + "|" + event.file
    await bot.send(event.file_name + " " + b64decode(event.file, validate=True).decode("utf8"))


@service.on_fullmatch("forward", prefix=False)
async def forward_reply(bot, event):
    data = [RM.peek(rid) for rid in event.node_media_ids.values()]
    await bot.send("|".join(data))


timeline_result = {}
dialogue_result = {}


async def invoke_adapter(ws, msg, *, meta=False, http=False, slots=None):
    if meta:
        return await handler.handle_meta_event(ws, msg)
    if slots is not None:
        return await handler.run_inbound_event(ws, msg, slots)
    return await handler.handle_event(ws, msg, is_http=http)


@service.on_fullmatch("identity", prefix=False)
async def identity(bot, event):
    await bot.send("|".join((event.WS_BOT_ID, event.bot_id, event.real_bot_id, event.bot_self_id,
                             event.user_id, str(event.user_pm), str(event.task_event is not None))))


@service.on_fullmatch("connection", prefix=False)
async def connection(bot, event):
    from gsuid_core.bot import _Bot, BOT_RETAIN_TIMEOUT, call_bot
    from gsuid_core.gss import GsServer, gss
    from gsuid_core.message_history import get_history_manager

    assert call_bot() is bot and GsServer() is gss
    assert BOT_RETAIN_TIMEOUT == 300.0 and isinstance(bot.bot, _Bot)
    assert handler._Bot is _Bot and bot.bot is gss.active_bot[event.WS_BOT_ID]
    assert bot.logger is bot.bot.logger and bot.bot.bot is gss.active_ws[event.WS_BOT_ID]
    manager = get_history_manager()
    query = dict(bot_id=event.bot_id, bot_self_id=event.bot_self_id,
                 target_type=event.user_type, target_id=event.user_id)
    assert manager.resolve_ws_bot_id(**query) == event.WS_BOT_ID
    chosen = manager.pick_active_ws_bot_id(ws_bot_id="stale", active_bots=gss.active_bot, **query)
    assert chosen == (event.WS_BOT_ID, True)
    await bot.send("|".join((chosen[0], bot.bot.connection_state, bot.bot.recall_capability_state)))


def counters(event):
    from copy import deepcopy
    from gsuid_core import global_val

    values = global_val.get_platform_val(event.real_bot_id, event.bot_self_id)
    dirty = global_val.bot_dirty[event.real_bot_id][event.bot_self_id]
    return dict(values=deepcopy(values), dirty=sorted((kind.value, key, name) for kind, key, name in dirty))


@service.on_fullmatch("dialogue", prefix=False)
async def dialogue(bot, event):
    from copy import deepcopy
    from gsuid_core.message_history import get_history_manager

    before = counters(event)
    answer = await bot.receive_resp("choose", timeout=5)
    assert answer and bot.ev is answer and answer.text == "selected"
    await bot.target_send("saved", "direct", event.user_id)
    await bot.send("done", extra_metadata={"origin": "command"})
    records = get_history_manager().get_history(event)
    destination = deepcopy(event)
    destination.bot_id = event.real_bot_id
    outgoing = get_history_manager().get_history(destination)
    dialogue_result.update(before=before, after=counters(event), roles=[item.role for item in records],
                           received=[item.content for item in records], sent=[item.content for item in outgoing],
                           reply=answer.msg_id, prompt=outgoing[-1].metadata["origin"])


@service.on_fullmatch("gate", prefix=False)
async def gate(bot, event):
    await bot.send("reached")


@service.on_meta("group_increase")
async def joined(bot, event):
    from gsuid_core.message_history import get_history_manager

    assert not get_history_manager().get_history(event)
    await bot.send(f"{event.command} {event.user_id} {event.group_id} {event.user_pm}")


forward_counts = []


@service.on_fullmatch("pages", prefix=False)
async def pages(bot, event):
    await bot.send(Message("node", [Message("text", name) for name in ("top", "middle", "bottom")]))
    forward_counts.append(counters(event)["values"]["send"])


@service.on_fullmatch("paged", prefix=False)
async def paged(bot, event):
    await bot.send(Message("node", [
        Message("at", "reader"), Message("text", "one"),
        Message("image_size", (2, 3)), Message("text", "two"),
    ]))


queued = []


@service.on_message("observe", prefix=False)
async def inspect_queue(bot, event):
    if event.raw_text == "queue":
        from gsuid_core.message_history import get_history_manager

        record = get_history_manager().get_history(event)[-1]
        queued.append(["listener", counters(event)["values"]["command"], len(record.metadata["command_keys"])])


@service.on_fullmatch("queue", prefix=False)
async def first(bot, event):
    queued.append(["first", counters(event)["values"]["command"]])


@service.on_keyword("ueue", prefix=False, block=True)
async def second(bot, event):
    queued.append(["second", counters(event)["values"]["command"]])
    await bot.send("done")


@service.on_keyword("eue", prefix=False)
async def excluded(bot, event):
    queued.append(["excluded"])


async def traffic_models():
    from datetime import date
    from gsuid_core import config
    from gsuid_core.utils.database import global_val_models as models

    options = config.SelectOption(["a"], provider=lambda: [("a", "A"), "b"], multi=True)
    key = date(2024, 1, 1), "fixture", "one"
    uid = "01234567-1234-4abc-a987-0123456789ab"
    candidates = [models.Uuid4CandidateRow(i, word, *key) for i, word in enumerate((uid, "lookup", uid))]
    ids, keys = models.collect_uuid4_analysis_ids(candidates)
    rows = [models.AnalysisRemainRow(*key, kind, target, count) for kind, target, count in (
        (models.DataType.USER, "actor", 1), (models.DataType.USER, "actor", 2),
        (models.DataType.GROUP, "room", 3),
    )]
    patch, = models.merge_type_aggs_to_patches(models.aggregate_remain_rows(rows), keys)
    return dict(patches=[ids, patch.command, patch.user_count, patch.group_count],
                options=options.resolve(), choices={k: v.resolve() for k, v in config.CONFIG_OPTIONS.items()},
                sample=config.plugins_sample, enum=[member.value for member in models.DataType])


@service.on_fullmatch("timeline", prefix=False)
async def timeline(bot, event):
    from base64 import b64encode
    from gsuid_core.ai_core.command_aside import capture
    from gsuid_core.ai_core.outbound import set_outbound_image_label, reset_outbound_image_label
    from gsuid_core.ai_core.persona.speaking_ctx import set_speaking_persona, reset_speaking_persona
    from gsuid_core.message_history import get_history_manager

    data = BytesIO()
    Image.new("RGB", (2, 2), "blue").save(data, format="PNG")
    inline = "base64://" + b64encode(data.getvalue()).decode()
    key = capture.current_command_key()
    assert key.endswith(f".timeline#{id(unwrap(timeline))}"), key
    token = capture.begin_capture()
    persona = set_speaking_persona("example")
    label = set_outbound_image_label("blue square")
    try:
        await bot.send("first")
        await bot.send(Message("node", [Message("text", "notice"), Message("image", inline)]))
        await bot.send(Message("image", inline), extra_metadata={"outbound_visual_digest": "blue", "origin": "fixture"})
    finally:
        reset_outbound_image_label(label)
        reset_speaking_persona(persona)
        pieces = capture.end_capture(token)
    entries = get_history_manager().get_history(event)
    assert [item.role for item in entries] == ["user", "assistant", "assistant", "assistant"]
    assert entries[0].metadata["command_keys"] == [key]
    assert all(item.metadata["command_key"] == key for item in entries[1:])
    ref = entries[2].metadata["node"][1]["resource_id"]
    image, = entries[3].metadata["image_id_list"]
    assert RM.peek(ref) == RM.peek(image) == inline
    assert entries[3].metadata["visual_digests"] == {image: "blue"}
    assert entries[3].metadata["origin"] == "fixture" and "outbound_visual_digest" not in entries[3].metadata
    timeline_result[event.user_type] = dict(
        traffic=counters(event),
        shape=capture.reply_shape(pieces),
        content=[item.content.replace(ref, "<image>") for item in entries],
        replies=[[item.metadata[k] for k in ("speech_channel", "sender", "persona_name")] for item in entries[1:]],
    )


async def forwarded_media():
    from gsuid_core.ai_core import history_format as fmt
    from gsuid_core.message_history import get_history_manager, node_items_to_history, register_node_media
    from gsuid_core.models import NODE_MAX_MEDIA, format_node_preview

    async def process(key, *parts):
        return await handler.msg_process(MessageReceive(
            user_type="group", user_id="one", bot_id="adapter", bot_self_id="receiver",
            sender={"nickname": "Reader"}, msg_id=key, group_id="room", content=list(parts),
        ))

    manager = get_history_manager()
    before = RM.resource_count
    url = "https://example.invalid/photo.png"
    source = Message("node", [
        Message("text", "Title"), Message("image", url),
        Message("node", [Message("record", b"sound"), Message("video", b"video")]),
        Message("image", "base64://cGlj"),
    ])
    first = await process("first", source)
    ids = first.node_media_ids
    assert list(ids) == [1, 3, 4, 5] and not first.image_id_list
    assert [RM.peek(rid) for rid in ids.values()] == [url, b"sound", b"video", "base64://cGlj"]
    original = handler._record_inbound_history(first)
    assert original.content == format_node_preview(first.node, media_ids=ids)
    assert original.metadata["node"] == node_items_to_history(first.node, media_ids=ids)
    assert not original.metadata["node_from_quote"]
    assert manager.resolve_resource_fallback(ids[1]) == (url, "room")
    assert manager.resolve_resource_fallback(ids[5]) == (None, "room")
    assert manager.attach_visual_digest("", ids[1], " short   note ")
    assert manager.lookup_visual_digests(group_id="room", user_id="one", image_ids=[ids[1]]) == {ids[1]: "short note"}
    quoted = await process("second", Message("reply_id", "first"), Message("image", "link://" + url),
                           source, Message("text", "read it"))
    assert not quoted.image_id_list and not quoted.reply_image_id_list and quoted.image is None
    assert all(item.type != "image" for item in quoted.content)
    reply = handler._record_inbound_history(quoted)
    assert reply.metadata["node_from_quote"] and quoted.node_media_ids == ids
    assert quoted.reply == original.content and RM.resource_count == before + 4
    reused = Message("node", [Message("image", ids[1]), Message("image", ids[1])])
    replaced = await process("third", reused, Message("node", [Message("video", b"discard")]), reused)
    assert replaced.node_media_ids == {0: ids[1], 1: ids[1]} and RM.resource_count == before + 4
    assert register_node_media(reused.data, max_items=1) == {0: ids[1]}
    assert "resource_id" not in node_items_to_history(first.node, register_media=False)[1]
    capped = await process("cap", Message("node", [Message("image", b"x")] * (NODE_MAX_MEDIA + 3)))
    assert len(capped.node_media_ids) == NODE_MAX_MEDIA == 32
    for rid in capped.node_media_ids.values():
        RM.unregister(rid)
    assert RM.resource_count == before + 4
    assert register_node_media([Message("image", rid)]) == {}

    ctx = ToolContext(extra={})
    fmt.note_thread_handles_in_text(ctx, first.node_media_ids[1] + " " + original.content)
    fmt.note_thread_handle(ctx, "invalid")
    assert fmt.noted_thread_handles(ctx) == list(ids.values())
    fmt.remember_silence_handles(first, list(ids.values()))
    fmt.remember_silence_handles(first, list(ids.values()))
    entries = manager.get_history(first)
    assert len(entries) == 3 and not fmt.is_persona_speech(entries[-1])
    assert manager.mark_command_hit(first, "second")
    result = dict(
        preview=quoted.reply, metadata=reply.metadata["node"], handles=fmt.extract_thread_handles(original.content),
        prompt=fmt.history_to_prompt(entries), messages=fmt.history_to_messages(entries, include_system=False),
        custom=fmt.history_to_prompt(entries, format_template="{index} {user_id}: {content}"),
        fields=fmt.outbound_history_fields(set(), target_type="group", sender_id="one"),
        recipients=entries[-1].metadata, limit=len(capped.node_media_ids),
    )
    assert "read it" not in result["prompt"]
    encoded = json.dumps(result, ensure_ascii=False)
    for index, rid in ids.items():
        RM.unregister(rid)
        encoded = encoded.replace(rid, f"{rid[:3]}_{index}")
    assert RM.resource_count == before
    return json.loads(encoded)


async def image_content():
    from gsuid_core.utils.fonts.fonts import core_font
    from gsuid_core.utils.image.qrcode import make_qrcode
    from gsuid_core.utils.message import send_diff_msg, send_msg_to_master
    from pydantic_ai.messages import BinaryContent, ImageUrl, ModelRequest, ToolReturnPart, UserPromptPart

    assert await send_diff_msg(None, 3, {1: "unused"}) is None
    assert await send_msg_to_master("no configured recipient") is None
    qr = make_qrcode("fixture", size=89, box_size=2, back_color=None, fill_color=(12, 56, 34))
    assert qr.mode == "RGBA"
    tinted = await image_tools.shift_image_hue(qr, 8)
    bg = Image.new("RGBA", (106, 106), (18, 32, 20, 245))
    image_tools.easy_paste(bg, tinted, (53, 53), "c")
    width = image_tools.get_font_x(core_font(18), "中文 A")
    path = get_res_path(NAME) / "input.png"
    data = path.read_bytes()
    uri = image_tools.image_to_base64(data)
    assert uri == image_tools.image_to_base64(BytesIO(data)) == image_tools.image_to_base64(path)
    payload = uri.split(",", 1)[1]
    for source in (uri, payload, "base64://" + payload, path, str(path), data, BytesIO(data)):
        assert image_tools.normalize_image_to_url_or_data(source) == uri
    assert image_tools.normalize_image_to_url_or_data(" link://https://example.invalid/pic ") == "https://example.invalid/pic"
    assert image_tools.normalize_image_to_url_or_data(None) == ""
    a = image_io.image_bytes_to_provider_part(data, "image/png", "openai")
    assert isinstance(a, ImageUrl) and a.url == uri
    binary, error = image_io.to_provider_image_content(uri, " Google ")
    assert not error and isinstance(binary[0], BinaryContent) and binary[0].data == data
    assert image_io.to_provider_image_content(data, "anthropic") == (binary, None)
    ref = ModelRequest(parts=[UserPromptPart(["image", a]), ToolReturnPart("tool", [a, 2])])
    converted, = image_io.adapt_messages_images_for_model([ref], "gemini")
    assert converted is not ref and ref.parts[0].content[1] is a and ref.parts[1].content[0] is a
    assert converted.parts[0].content[1] == converted.parts[1].content[0] == binary[0]
    restored, = image_io.adapt_messages_images_for_model([converted], "openai")
    assert restored.parts[0].content[1].url == restored.parts[1].content[0].url == uri
    return [width, sha256(bg.tobytes()).hexdigest(), sha256(image_tools.image_to_base64(bg).encode()).hexdigest(),
            [image_io.provider_prefers_binary_image(p) for p in ("google", "gemini", "openai", "anthropic", None)]]


async def pinned_media():
    cache = ResourceManager()
    with Image.new("RGB", (960, 480), (64, 128, 96)) as bitmap:
        key = cache.register(bitmap)
    assert not await cache.pin_group_image(key, "../invalid", b"invalid")
    assert await cache.pin_group_image(key, "room", await cache.get(key))
    cache._ttl_seconds = -1
    assert cache._cleanup_expired() == 1 and cache.resource_count == 0
    assert not cache.has(key) and cache.has(key, group_id="room")
    pinned = await cache.get(key, group_id="room")
    with Image.open(BytesIO(pinned)) as image:
        assert image.size == (800, 400) and image.format == "WEBP"
    return dict(groups=cache.count_pinned_groups(), digest=sha256(pinned).hexdigest())


async def media():
    assert handler.RM is RM
    cooldown = CooldownTracker()
    assert not cooldown.is_on_cooldown("actor", 60)
    assert cooldown.is_on_cooldown("actor", 60)
    assert not cooldown.is_on_cooldown("other", 60)
    levels = [await handler.get_user_pml(MessageReceive(user_id="actor", user_pm=value))
              for value in (-1, 0, 1, 2, 3, 6)]
    assert levels == [2, 2, 1, 2, 3, 6]
    message = MessageReceive(bot_id="adapter:test", bot_self_id="receiver", user_id="actor",
                             user_type="direct", user_pm=3, content=[
        Message("reply_id", "previous"), Message("image", "base64://YQ=="),
        Message("at", "receiver"), Message("text", " body "), Message("image", "base64://Yg=="),
        Message("record", "sound"), Message("video", "clip"),
    ])
    event = await handler.msg_process(message)
    assert event.is_tome and event.quote_auto_at and event.reply_image_id_list == [event.image_id]
    assert event.bot_id == "adapter" and event.real_bot_id == "adapter:test"
    assert RM.get_raw(event.audio_id) == "sound" and RM.peek(event.video_id) == "clip"
    assert [await RM.get(rid) for rid in event.image_id_list] == [b"a", b"b"]
    assert await image_tools.change_ev_image_to_bytes(event.image_list) == [b"a", b"b"]
    assert await image_tools.change_ev_image_to_bytes([]) is None
    assert image_io.decode_local_or_inline_image_bytes("https://example.invalid") == (None, None)
    assert image_io.decode_local_or_inline_image_bytes("YQ==") == (b"a", None)
    assert image_io.decode_local_or_inline_image_bytes(b"abc") == (b"abc", None)
    cache = ResourceManager()
    assert cache.register_file("empty|") is None
    file_id = cache.register_file("sample|base64://YQ==")
    assert file_id.startswith("fil_") and cache.peek(file_id) == "sample|base64://YQ=="
    with Image.new("RGBA", (32, 24), (40, 80, 120, 128)) as bitmap:
        image_id = cache.register(bitmap)
        data = await cache.get(image_id)
        assert data == await image_tools.change_ev_image_to_bytes(bitmap)
        reduced = image_io.reencode_image(bitmap, target_edge=16)
        assert reduced == image_io.normalize_inline_image(data, target_edge=16)
    uri, raw, mime = image_io.bytes_to_data_uri(data)
    assert mime == "image/png" and raw == data and uri.startswith("data:image/png;base64,")
    assert image_io.slice_large_image_for_vision(data) is None
    assert image_io.decode_local_or_inline_image_bytes(uri) == (data, None)
    assert image_io.decode_local_or_inline_image_bytes(BytesIO(data)) == (data, None)
    path = get_res_path(NAME) / "input.png"
    path.write_bytes(data)
    assert await image_tools.change_ev_image_to_bytes(str(path)) == data
    assert image_io.decode_local_or_inline_image_bytes(path) == (data, None)
    assert cache.resource_count == 2 and cache.has(image_id)
    cache._max_total_bytes = 5
    small = cache.register_audio(b"abc")
    assert not cache.has(image_id) and not cache.has(file_id) and cache.has(small)
    cache.register_video(b"def")
    assert not cache.has(small) and cache.resource_count == 1
    cache._ttl_seconds = -1
    assert cache._cleanup_expired() == 1 and cache.resource_count == 0
    await cache.start_cleanup_loop()
    await cache.start_cleanup_loop()
    await cache.stop_cleanup_loop()
    assert cache._cleanup_task is None
    try:
        await cache.get("missing")
    except ValueError as exc:
        missing = str(exc)
    else:
        raise AssertionError("missing media reference resolved")
    return dict(levels=levels, missing=missing, image=sha256(data).hexdigest(),
                resized=sha256(reduced[0]).hexdigest(), bad=image_io.not_image_error_message("sample", b"bad"),
                segments=[item.type for item in event.content], text=event.text,
                prefixes=[rid[:4] for rid in [event.image_id, event.audio_id, event.video_id]])


async def services():
    from gsuid_core import aps, bot, gss, segment, subscribe, trigger
    from gsuid_core.config import get_res_path as configured_resources
    from gsuid_core.logger import logger
    from gsuid_core.utils.database import api, base_models
    from gsuid_core.utils.image import convert
    from sqlmodel import Field, SQLModel

    assert sv.Trigger is trigger.Trigger is handler.Trigger
    assert trigger.Bot is api.Bot is Bot
    assert api.Event is trigger.Event is subscribe.Event is image_tools.Event is Event
    assert sv.logger is bot.logger is handler.logger is logger
    assert sv.t is segment.t is bot.t is handler.t
    assert segment.text2pic is convert.text2pic
    assert image_tools.Image is segment.Image is convert.Image is Image
    assert configured_resources is image_tools.get_res_path is get_res_path
    assert subscribe.MessageSegment is bot.MessageSegment is segment.MessageSegment
    assert api.Bind is base_models.Bind and not api.is_wal
    assert base_models.Field is Field and base_models.SQLModel is SQLModel
    assert gss.remove_repeat_job is aps.remove_repeat_job
    assert sv.SL.plugins[NAME] is owner and sv.SL.lst["surface"] is service
    assert sv.SL.detail_lst[owner] == [service] and service.plugins is owner
    assert hash(owner) == hash(f"{owner.name}{owner.priority}{owner.pm}{owner.area}")
    assert sorted(service.TL["command"]) == ["fixedcheck", "fixedprobe", "samplecheck", "sampleprobe"]
    assert await query(None, Event(user_id="actor")) == "actor"
    failures = []
    for make in (sv.Plugins, sv.SV):
        try:
            make()
        except ValueError as exc:
            failures.append(str(exc))
    assert len(failures) == 2
    getters = [sv.get_plugin_prefixs, sv.get_plugin_force_prefixs, sv.get_plugin_prefix,
               sv.get_plugin_force_prefix, sv.get_plugin_available_prefix]
    values = [get(plugin_name=NAME) for get in getters]
    assert values == [["sample"], ["fixed"], "sample", "fixed", "fixed"]
    replacement = sv.Plugins(NAME, prefix=["sample"], force_prefix=["fixed"], force=True)
    assert owner is not replacement and owner == replacement
    assert sv.SL.plugins[NAME] is replacement and sv.SL.detail_lst[replacement] == [service]
    return dict(prefixes=json.loads(json.dumps(values)), errors=failures, triggers=sorted(service.TL["command"]))


class FixtureKit(kits.AgentKit):
    def register(self):
        @hooks.on_agent_hook(hooks.AgentHookPoint.AFTER_CONTEXT, kit_id=self.kit_id)
        def custom(ctx):
            ctx.append_user_hint("from kit")


async def agent_extensions():
    point = hooks.AgentHookPoint
    ctx_type = hooks.AgentHookContext
    before = hooks.hook_count()
    fired = []

    @hooks.on_agent_hook(point.AFTER_CONTEXT, priority=12, create_by=("TEST",), personas=("sample",))
    async def first(ctx):
        fired.append("first")

    @hooks.on_agent_hook(point.AFTER_CONTEXT, priority=8, timeout_ms=36, include_subagent=True)
    def earlier(ctx):
        fired.append("earlier")

    @hooks.on_agent_hook(point.AFTER_CONTEXT, priority=12)
    async def second(ctx):
        fired.append("second")

    regs = hooks.hooks_for(point.AFTER_CONTEXT)
    assert [r.func for r in regs] == [earlier, first, second] and regs[0].timeout_ms == 36
    assert hooks.hooks_registered(point.AFTER_CONTEXT) and hooks.hook_count() == before + 3
    assert len(hooks.list_hooks()["AFTER_CONTEXT"]) == 3
    checks = [[r.matches(ctx_type(point.AFTER_CONTEXT, **inputs)) for r in regs] for inputs in (
        {}, dict(create_by="TEST", persona_name="sample"), dict(is_subagent=True),
        dict(is_framework=True), dict(is_correction=True)
    )]
    assert checks == [[True, False, True], [True] * 3, [True, False, False], [False] * 3, [False] * 3]
    ev = Event(user_type="direct", bot_id="adapter", bot_self_id="receiver", user_id="actor")
    ctx = ctx_type(point.AFTER_CONTEXT, ev=ev)
    assert (ctx.user_id, ctx.group_id, ctx.bot_id, ctx.bot_self_id) == ("actor", None, "adapter", "receiver")
    assert not hooks.hooks_enabled() and not hooks.should_fire(point.AFTER_CONTEXT)
    assert await hooks.fire_hooks(point.AFTER_CONTEXT, ctx) == hooks.HookDecision.CONTINUE
    assert not fired
    permissions = {}
    for stage in point:
        probe = ctx_type(stage)
        assert probe.spec == hooks.spec_for(stage) == hooks.HOOK_POINT_SPECS[stage]
        decisions = {}
        for op, args in (
            ("set_context_block", ("task", "example")), ("stash_retrieved", ("task", "result")),
            ("set_intent", ("工具",)), ("set_has_actionable", (True,)),
            ("append_user_hint", ("hint",)), ("ensure_tools", ("sample", "sample")),
            ("drop_tools", ("other",)), ("abort", ("reason",)), ("silence", ("reason",)),
        ):
            try:
                response = getattr(probe, op)(*args)
            except hooks.HookCapabilityError as error:
                decisions[op] = str(error)
            else:
                decisions[op] = response.decision.value if response is not None else True
        permissions[stage.value] = decisions
    assert permissions["H01"]["abort"] == "abort_run" and permissions["H01"]["silence"] == "silence"
    assert permissions["H00"]["abort"] != "abort_run"
    ctx.set_context_block("task", "  task  ")
    ctx.set_context_block("mood", "x" * 100)
    ctx.append_user_hint("user")
    ctx.current_kit_id = "gscore.sample"
    ctx.append_user_hint("kit")
    assert all(map(hooks.is_hook_hint, ctx.hints))
    composed = await compose.compose_dynamic_context(ctx)
    assert composed == (compose.join_blocks(ctx), False) and not fired
    assert composed[0].startswith("x" * 79 + "…\n\ntask") and composed[0].endswith(ctx.hint_text())
    assert hooks.drop_hooks_for_module(NAME + "Extra") == 0
    assert hooks.drop_hooks_for_module(NAME) == 3 and hooks.hook_count() == before

    assert await kits.load_enabled_kits() == []
    defaults = {slot.name: kits.resolve_slot_config(slot.name) for slot in kits.KIT_SLOTS}
    assert defaults["mood"] == ("gscore.mood",)
    for slot in ("mood", "inbound_observe", "persona_identity"):
        for suffix in ("a", "b"):
            name = f"fixture.{slot}.{suffix}"
            kit = FixtureKit(name, slot, name, owns_tools=("unused",))
            assert kits.register_agent_kit(kit) is kit and kits.get_kit(name) is kit
            if suffix == "b" and slot == "persona_identity":
                try:
                    kits.enable_kit(name)
                except kits.KitSlotError:
                    assert kits.occupants_of(slot) == ("fixture.persona_identity.a",)
                else:
                    raise AssertionError("sealed slot replaced without opt-in")
            assert kits.enable_kit(name, allow_replace_sealed=True)
            assert not kits.enable_kit(name)
        assert len(kits.kits_for_slot(slot)) == 2
    health = kits.slot_health()
    assert len(kits.list_kits()) == 6 and hooks.hook_count() == before + 4
    assert health["mood"] == ["fixture.mood.b"] and len(health["inbound_observe"]) == 2
    assert kits.disable_slot("inbound_observe") == 2
    assert not kits.disable_kit("fixture.inbound_observe.a")
    assert kits.unload_all_kits() == 2 and hooks.hook_count() == before
    kits.clear_kits()
    assert not kits.list_kits()
    return dict(order=[r.func.__name__ for r in regs], filters=checks, decisions=permissions,
                composed=composed, defaults=defaults, health=health, exports=[hooks.__all__, kits.__all__])


@register.on_ai_register
async def deferred():
    raise AssertionError("execution while AI is disabled")


class TestEmbedding(EmbeddingProvider):
    @property
    def dimension(self):
        return 2

    def embed_sync(self, texts):
        return [[float(len(text)), 0.5] for text in texts]


async def registration():
    assert not ai_config.get_config("enable").data
    assert register.on_ai_register(deferred) is deferred
    assert register.has_pending_ai_register_hooks(NAME)
    assert not register.has_pending_ai_register_hooks("Other")
    assert await register.run_ai_register_hooks(NAME) == 0
    assert register.unregister_ai_register_hooks_of_plugin(NAME) == 1
    assert not register.has_pending_ai_register_hooks(NAME)
    record = ManualKnowledgeBase(id="sample", plugin=NAME, title="fixture", content="a", tags=["one"])
    assert register.add_manual_knowledge(record)
    assert not register.add_manual_knowledge(record)
    assert register.update_manual_knowledge("sample", {"title": "changed", "tags": []})
    row = register.get_manual_entity("sample")
    assert row["source"] == "manual" and row["title"] == "changed"
    assert row in register.get_manual_entities()
    assert register.delete_manual_knowledge("sample")
    assert not register.delete_manual_knowledge("sample")
    assert register.get_manual_entity("sample") is None

    ev = Event(user_type="direct", bot_id="fixture", user_id="actor")
    bot = Bot(None, ev)
    ctx = SimpleNamespace(deps=ToolContext(bot=bot, ev=ev))

    def check(ctx, deps, who: Event, sender: Bot, arg):
        return (ctx.deps is deps and who is ev and sender is bot, arg)

    async def refuse(event, bot):
        return event.user_id != bot.uid, "denied"

    checks = [
        await register.run_tool_check_func(check, ctx, {"arg": 17}),
        await register.run_tool_check_func(refuse, ctx),
        await register.run_tool_check_func(lambda: False, ctx),
    ]
    assert checks[0] == (True, "17") and checks[1] == (False, "denied") and not checks[2][0]
    for _ in range(3):
        tool_health.record_tool_failure("sample", "example")
    assert tool_health.is_tool_frozen("sample")
    snapshot = tool_health.get_tool_health_snapshot(1)
    tool_health.record_tool_success("sample")
    assert tool_health.is_tool_frozen("sample")

    entity_index.register_entity_surface("sample item", "alpha", NAME)
    assert entity_index.lookup_surface("sample item") is None
    entity_index.register_entity_surface("sampleitem", "alpha", NAME)
    ref = entity_index.lookup_surface("sampleitem")
    assert ref.canonical_for(NAME) == "alpha"
    entity_index.register_entity_surface("sampleitem", "beta", "other")
    assert ref.is_ambiguous
    matches = [asdict(hit) for hit in entity_index.find_entities_in_text("sampleitem")]
    assert matches
    entity_index.clear_entity_index()
    assert not entity_index.get_entity_index()

    entry = embedding_registry.EmbeddingProviderEntry
    try:
        embedding_registry.register_embedding_provider(entry("local", TestEmbedding))
    except ValueError:
        pass
    else:
        raise AssertionError("overrode built-in provider")
    item = entry("fixture", TestEmbedding, plugin=NAME)
    for _ in range(2):
        embedding_registry.register_embedding_provider(item)
    assert embedding_registry.get_external_provider("fixture") is item
    assert embedding_registry.list_external_providers()["fixture"] is item
    choices = ai_config.get_config("embedding_provider").options
    assert choices.count("fixture") == AI_CONFIG["embedding_provider"].options.count("fixture") == 1
    client = item.factory()
    assert client.supports(EmbeddingModality.TEXT)
    vectors = await client.embed(["abc", "text"])
    assert vectors == [[3.0, 0.5], [4.0, 0.5]]
    assert await client.embed_single("abc") == vectors[0]
    remote = embedding.OpenAIEmbeddingProvider(
        "https://example.invalid", "", "text-embedding-3-small",
        modalities={EmbeddingModality.TEXT, EmbeddingModality.IMAGE},
    )
    assert remote.dimension == 1536 and remote.supports(EmbeddingModality.IMAGE)
    assert embedding.reset_embedding_provider() is None
    try:
        embedding.get_embedding_provider()
    except RuntimeError as error:
        disabled = [type(error).__name__, str(error)]
    else:
        raise AssertionError("created a provider when AI was disabled")
    assert base.init_embedding_model() is None and base.client is None
    errors = []
    for action in (base.get_strict_dimension, base.ensure_embedding_dimension):
        try:
            if action is base.get_strict_dimension:
                action()
            else:
                await action()
        except RuntimeError as error:
            errors.append(type(error).__name__)
    assert len(errors) == 2
    return dict(row=row, checks=checks, health=snapshot, matches=matches,
                brief=make_schema_brief("Read the current summary.\n\nDetails"),
                providers=embedding_registry.list_embedding_providers(), choices=choices,
                vectors=vectors, errors=errors, dimension=base.get_dimension(), disabled=disabled,
                remote=[remote.dimension, remote.max_input_tokens], exports=sorted(embedding.__all__),
                point=base.get_point_id("fixture"), checksum=base.calculate_hash(row))


async def administration():
    from gsuid_core.utils.database import models
    from gsuid_core.webconsole.setup_frontend import setup_frontend_b

    assert site is mount_app.site and GsAdminModel is mount_app.GsAdminModel
    assert PageSchema is mount_app.PageSchema and setup_frontend_b is webconsole.setup_frontend_b
    assert mount_app.UserDatabase.model is models.CoreUser
    assert mount_app.GroupDatabase.model is models.CoreGroup
    assert mount_app.SubscribeAdmin.model is models.Subscribe
    legacy = mount_app.get_legacy_mihoyo_admins()
    labels = {}
    for key, model in (("CKAdmin", "GsUser"), ("PushAdmin", "GsPush"),
                       ("CacheAdmin", "GsCache"), ("BindAdmin", "GsBind")):
        cls = getattr(mount_app, key)
        assert cls is legacy[key] and cls.model is getattr(models, model)
        labels[key] = cls.page_schema.model_dump()

    class Inventory(GsAdminModel):
        page_schema = PageSchema(label="Inventory", icon="item")

    class Other(GsAdminModel):
        pass

    assert site.register_admin(Inventory, Inventory) is Inventory
    assert site.plugins_page[NAME] == [Inventory, Inventory]
    local = mount_app.Site()
    local.plugins_page[NAME + ".py"] = [Inventory]
    local.plugins_page["other"] = [Other, Inventory]
    local.register_admin(Inventory, Other, _ADD=True)
    removed = local.unregister_plugin_admins(NAME, lambda cls: cls is Inventory)
    assert removed == 3 and local.plugins_page == {"other": [Other]} and list(local._registered) == [Other]
    assert site.unregister_plugin_admins(NAME, lambda cls: cls is Inventory) == 2
    assert site.unregister_plugin_admins(NAME, lambda cls: cls is Inventory) == 0
    return dict(exports=webconsole.__all__, removed=removed, labels=labels, key=Inventory.pk_name)


async def mirrors():
    root = "https://github.com/example/SurfaceFixture"
    plugin_registry.reclassify_with_store({NAME: root}, persist=False)
    entries = mirror.get_available_mirrors()
    urls = []
    for url in [root + ".git", "git@github.com:example/SurfaceFixture.git", "not-a-repository"]:
        urls.append([mirror.detect_mirror(url), [
            mirror.build_mirror_url(url, item["value"], mirror_type=item["type"]) for item in entries
        ]])
    assert await mirror.get_remote_url(SOURCE) is None
    assert await mirror.get_all_plugins_git_info(fresh=True) == []
    info = await mirror.get_plugin_git_info(SOURCE)
    assert not info["is_git_repo"] and Path(info.pop("path")) == SOURCE
    outcome = await mirror.set_plugin_mirror_detail(SOURCE, "")
    assert not outcome.success and outcome.status == "failed"
    assert await mirror.set_plugin_mirror(SOURCE, "") == (False, outcome.message)
    assert await mirror.set_all_plugins_mirror_detailed("") == []
    assert await mirror.set_all_plugins_mirror("") == []
    return dict(info=info, result=[outcome.status, outcome.message], entries=entries, urls=urls,
                configured=[mirror.get_current_mirror_config(), mirror.get_current_mirror_mode()])


def pixels(data):
    with Image.open(BytesIO(data)) as image:
        assert image.width > 0 and image.height > 0
        rgba = image.convert("RGBA")
        assert any(low < high for low, high in rgba.getextrema())
        return [image.format, image.size, sha256(rgba.tobytes()).hexdigest()]


async def rendering():
    root = get_res_path("surface")
    md = root / "doc.md"
    css = root / "style.css"
    md.write_text("| A | B |\n|---|---|\n| 示例 | 3 |", encoding="utf8")
    css.write_text("body { color: #f5678b; }", encoding="utf8")
    assert html.init_html_fontconfig()
    assert html.register_html_font(FONT_ORIGIN_PATH, name="FixtureFamily", plugin=NAME)
    assert html.register_html_font(FONT_ORIGIN_PATH.read_bytes(), name="FixtureFamily", plugin=NAME)
    fonts = [asdict(font) for font in html.get_registered_html_fonts() if font.name == "FixtureFamily"]
    assert len(fonts) == 1
    errors = []
    for font in (b"", root / "absent.ttf"):
        try:
            html.register_html_font(font, name="FixtureFamily", plugin=NAME)
        except (ValueError, FileNotFoundError) as exc:
            errors.append(type(exc).__name__)
    assert len(errors) == 2
    images = {
        "md": pixels(await html.render_md_to_bytes(md_path=str(md), css_path=str(css), dark=True)),
        "text": pixels(await html.render_text_to_bytes("中文 ABC 123", css_path=str(css), image_format="jpeg")),
        "html": pixels(await html.render_html_to_bytes(
            "<b>数字 1~5</b>", font_name="FixtureFamily", max_width=360, device_height=120,
            allow_refit=False, image_format="webp"
        )),
    }
    assert html.unregister_html_fonts(NAME) == 1
    assert html.unregister_html_fonts(NAME) == 0
    assert not any(font.name == "FixtureFamily" for font in html.get_registered_html_fonts())
    table = table_rewrite.rewrite_tables_for_takumi("<table><tr><td>x</td></tr></table>")
    svg = mermaid_ink.adapt_mermaid_svg('<svg xmlns="http://www.w3.org/2000/svg"><rect width="3"/></svg>')
    cards = {
        "summary": ("Summary <tag>", ["one", "two"]),
        "ranking": ("Rank", [("a", "10")]),
        "comparison": ("Compare", ["left", "right"], [["a", "1"]]),
        "quote": ("中文引文",), "metrics": ("Test", [("total", "2")]),
        "notice": ("Notice", "hello"), "steps": ("Steps", [("one", "two")]),
        "code": ("print(1)",), "weather": ("Weather",),
        "news": ("News", [("a", "b", "c", "d")]), "board": ("Board",),
    }
    assert set(im_templates.__all__) == {prefix + key + "_card" for key in cards for prefix in ("", "render_")}
    markup = {}
    for name, args in cards.items():
        raw = getattr(im_templates, name + "_card")(*args)
        assert "<tag>" not in raw
        markup[name] = sha256(raw.encode()).hexdigest()
        images[name] = pixels(await getattr(im_templates, "render_" + name + "_card")(*args))
    return dict(fonts=fonts, errors=errors, table=table, svg=svg, markup=markup, images=images)
