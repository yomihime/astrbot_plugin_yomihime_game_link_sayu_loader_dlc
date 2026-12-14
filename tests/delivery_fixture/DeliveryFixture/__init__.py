"""Exercise ordinary replies interleaved with explicit same-user delivery."""

import asyncio

from gsuid_core.segment import MessageSegment
from gsuid_core.sv import SV

service = SV("Delivery fixture")
saved = None


@service.on_fullmatch("deliver", prefix=False)
async def deliver(bot, ev):
    global saved
    saved = bot
    await bot.send("first")
    assert await bot.target_send(
        [MessageSegment.at(ev.user_id), MessageSegment.text("second")], "direct", ev.user_id
    ) is None
    await bot.send("third")


@service.on_fullmatch("foreign", prefix=False)
async def foreign(bot, ev):
    ev.user_id = "other"
    await bot.target_send("wrong recipient", "direct", ev.user_id)


@service.on_fullmatch("detached", prefix=False)
async def detached(bot, ev):
    await asyncio.create_task(bot.target_send("wrong task", "direct", ev.user_id))


@service.on_fullmatch("expired", prefix=False)
async def expired(bot, ev):
    await saved.target_send("previous command", "direct", ev.user_id)
