"""Ordinary GsCore plugin exercising media, targeted responses and prompts."""

from base64 import b64decode
from hashlib import sha256
from io import BytesIO
import wave

from PIL import Image

from gsuid_core.models import Message
from gsuid_core.segment import MessageSegment as Segment
from gsuid_core.gss import gss
from gsuid_core.sv import SV
from gsuid_core.utils.image.image_tools import change_ev_image_to_bytes


service = SV("parcel", area="ALL")
moderators = SV("parcel-moderators", area="GROUP", pm=3)
service.plugins.bot_black_list.append("blocked-bot")
connections = []
buffer = BytesIO()
Image.new("RGB", (5, 3), (90, 42, 190)).save(buffer, "PNG")
picture = buffer.getvalue()
payload = bytes(range(256)) * 300
sound = BytesIO()
with wave.open(sound, "wb") as writer:
    writer.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
    writer.writeframes(b"\x01\x00\xff\xff" * 400)
audio = sound.getvalue()


@gss.on_bot_connect
async def connected():
    connections.append(tuple(gss.active_bot))


@service.on_fullmatch("channel", prefix=False, block=True)
async def channel(bot, ev):
    from gsuid_core import bot as api

    assert len(connections) == 1 and connections[0] == (ev.WS_BOT_ID,)
    assert bot.bot is gss.active_bot[ev.WS_BOT_ID] and bot.logger is bot.bot.logger
    assert api.enable_buttons_platform is api.isb
    assert api.enable_markdown_platform is api.ism
    assert api.enable_Template_platform is api.isc
    assert api.button_row_num == api.bm_config.get_config("ButtonRow").data
    target = ev.group_id or ev.user_id
    ids = await bot.send("no receipt", wait_recall=True)
    assert ids == []
    await bot.unsend(ids)
    assert await bot.target_send("same route", ev.user_type, target, wait_recall=True) == []
    state = f"{bot.bot.connection_state} {bot.bot.recall_capability_state}"
    await bot.bot.target_send(state, ev.user_type, target, ev.real_bot_id, ev.bot_self_id)


@service.on_fullmatch("unbound", prefix=False, block=True)
async def unbound(bot, ev):
    await bot.bot.target_send("escaped", ev.user_type, ev.group_id or ev.user_id,
                              ev.real_bot_id, "other-receiver")


@service.on_fullmatch("motion", prefix=False, block=True)
async def motion(bot, ev):
    from gsuid_core.utils.resource_manager import RM

    assert ev.video_id_list == [ev.video_id]
    movie = next(part.data for part in ev.content if part.type == "video")
    assert RM.peek(ev.video_id) == movie
    await bot.send(Segment.video(movie))
    await bot.send(Segment.node(["title", Segment.image(picture), "detail"]))
    out = BytesIO()
    draft = Image.new("P", (2, 2), 0)
    draft.putpalette([2, 7, 9, 130, 4, 1] + [0] * 762)
    second = draft.copy()
    second.paste(1, (0, 0, 2, 2))
    draft.save(out, "GIF", save_all=True, append_images=[second], optimize=False)
    await bot.send(Segment.image(out.getvalue()))


@service.on_fullmatch("parcel", prefix=False, block=True)
async def parcel(bot, ev):
    await bot.send(["first", Segment.image(picture), "second"])
    await bot.send(Segment.file(payload, "原件.bin"))
    await bot.target_send(Segment.record(audio), ev.user_type, ev.group_id or ev.user_id)
    if ev.group_id:
        await bot.send([Message("reply", ev.msg_id), "end"], at_sender=True)


async def describe(event):
    assert event.file_type == "base64"
    image = await change_ev_image_to_bytes(event.image)
    body = b64decode(event.file, validate=True)
    return f"{event.file_name} {len(body)} {sha256(image + body).hexdigest()}"


@service.on_fullmatch("inspect", prefix=False, block=True)
async def inspect_media(bot, ev):
    await bot.send(await describe(ev))
    await bot.send("received")


@service.on_fullmatch(("question", "upload"), prefix=False, block=True)
async def question(bot, ev):
    reply = await bot.receive_resp(["which?", Segment.image(picture)], timeout=8)
    assert reply is bot.ev and reply.msg_id != ev.msg_id
    assert reply.group_id == ev.group_id and reply.user_id == ev.user_id
    assert reply.bot_self_id == ev.bot_self_id
    await bot.target_send(reply.text or "media only", ev.user_type, ev.group_id or ev.user_id)
    await bot.send(await describe(reply))


@service.on_fullmatch("wrong", prefix=False, block=True)
async def wrong_target(bot, ev):
    await bot.target_send("escaped", "direct", "someone-else")


@moderators.on_fullmatch("identity", prefix=False, block=True)
async def identity(bot, ev):
    assert ev.at_bot and ev.at_list == [ev.user_id] and ev.is_tome
    assert ev.reply_id and ev.reply_id != ev.msg_id
    await bot.send(f"{ev.sender['nickname']} {ev.sender['role']} {ev.user_pm}")
    await bot.send(" ".join(part.type for part in ev.content))
