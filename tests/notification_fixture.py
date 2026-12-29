"""An ordinary GsCore plugin shared by both notification transports."""

import asyncio
from datetime import datetime, timedelta, timezone
from io import BytesIO
import wave

from PIL import Image

from gsuid_core.aps import scheduler
from gsuid_core.gss import gss
from gsuid_core.models import Message
from gsuid_core.segment import MessageSegment as Segment
from gsuid_core.subscribe import gs_subscribe
from gsuid_core.sv import SV
from gsuid_core.utils.boardcast.send_msg import send_board_cast_msg

sv = SV("notice")
completed = []
held = []


def parcel():
    image, sound = BytesIO(), BytesIO()
    Image.new("RGB", (5, 3), (30, 80, 50)).save(image, "PNG")
    with wave.open(sound, "wb") as writer:
        writer.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        writer.writeframes(b"\x01\x00\xff\xff" * 400)
    return [
        Segment.text("first"), Segment.image(image.getvalue()),
        Segment.text("second"), Segment.image(image.getvalue()),
        Segment.file(b"transcript", "收件.txt"), Segment.record(sound.getvalue()),
    ]


@sv.on_fullmatch("remember", prefix=False, block=True)
async def register(bot, ev):
    await gs_subscribe.add_subscribe("session", ev.user_type, ev, uid="sample")
    await gs_subscribe.update_subscribe_data("session", ev.user_type, ev, "saved", uid="sample")
    await bot.send("registered")


@sv.on_fullmatch("forget", prefix=False, block=True)
async def forget(bot, ev):
    await gs_subscribe.delete_subscribe("session", ev.user_type, ev, uid="sample", WS_BOT_ID=ev.WS_BOT_ID)
    await bot.send("removed")


@sv.on_fullmatch("inspect", prefix=False, block=True)
async def inspect(bot, ev):
    rows = await gs_subscribe.get_subscribe(ev.user_type, ev.user_id, ev.bot_id, ev.user_type)
    await bot.send("records=" + ",".join(row.extra_data for row in rows))


@sv.on_fullmatch("whisper", prefix=False, block=True)
async def whisper(bot, ev):
    await bot.target_send("private", "direct", ev.user_id)


@sv.on_fullmatch("sequence", prefix=False, block=True)
async def sequence(bot, ev):
    await bot.send("before")
    if ev.user_type == "group":
        await bot.target_send("middle", "direct", ev.user_id)
    else:
        rows = await gs_subscribe.get_subscribe(ev.user_type, ev.user_id, ev.bot_id, ev.user_type)
        row, = rows
        await row.send("middle")
    await bot.send("after")


async def report(kind, mode):
    try:
        rows = await gs_subscribe.get_subscribe(kind, uid="sample")
        if mode == "remember":
            held[:] = rows
        if mode == "replay":
            rows = held[:]
        for row in rows:
            if mode == "adapter":
                await gss.active_bot[row.WS_BOT_ID].target_send(
                    "adapter", kind, row.group_id or row.user_id, row.bot_id, row.bot_self_id
                )
            elif mode == "broadcast":
                item = {"bot_id": row.bot_id, "messages": [Message("text", "broadcast")]}
                await send_board_cast_msg({
                    "private_msg_dict": {row.user_id: [item]} if kind == "direct" else {},
                    "group_msg_dict": {row.group_id: item} if kind == "group" else {},
                })
            elif mode == "reassign":
                row.user_id = "unrelated"
                await row.send("unrelated")
            elif mode == "child":
                await asyncio.create_task(row.send("outlived"))
            elif mode == "media":
                assert await row.send(parcel()) == 0
            elif mode == "remember":
                continue
            else:
                assert await row.send("notice-" + row.extra_data) == 0
        completed.append(mode + "=" + str(len(rows)))
    except Exception as exc:
        completed.append(mode + ":" + type(exc).__name__)


@sv.on_prefix("later", prefix=False, block=True)
async def later(bot, ev):
    kind, mode = ev.text.split()
    completed.clear()
    await bot.send("scheduled")
    scheduler.add_job(
        report, "date", args=(kind, mode),
        run_date=datetime.now(timezone.utc) + timedelta(milliseconds=350),
    )


@sv.on_fullmatch("poll", prefix=False, block=True)
async def poll(bot, ev):
    await bot.send("/".join(completed) or "waiting")
