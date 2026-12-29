"""Self-owned GsCore service used with a synthetic direct adapter."""

from copy import copy

from gscore_sdk import Context, Event, Plugin
from gsuid_core.sv import SV
from gsuid_core.trigger_index import reset_trigger_index

sdk = Plugin("DialogueFixture")
service = SV("dialogue", area="DIRECT")


@service.on_fullmatch("dialogue", prefix=False, block=True)
async def dialogue(bot, ev):
    await bot.send("before")
    single = await bot.receive_resp("choose", timeout=8)
    assert single is bot.ev and single.msg_id != ev.msg_id
    assert not bot.receive_tag and bot.session_id not in bot.get_instances()
    second = await bot.receive_mutiply_resp("again", timeout=8)
    third = await bot.receive_mutiply_resp(timeout=8)
    assert bot.ev is single and len({v.msg_id for v in (single, second, third)}) == 3
    for answer in (single, second, third):
        assert answer.user_id == ev.user_id and answer.bot_id == ev.bot_id
        assert answer.bot_self_id == ev.bot_self_id and answer.user_pm == ev.user_pm
        assert answer.user_type == "direct" and not answer.group_id
    result = "result=" + "/".join(v.text for v in (single, second, third))
    await bot.target_send(result, "direct", single.user_id)


@service.on_fullmatch("expired", prefix=False, block=True)
async def expired(bot, ev):
    assert await bot.receive_resp("single wait", timeout=0.08) is None
    assert not bot.receive_tag and bot.session_id not in bot.get_instances()
    try:
        await bot.receive_mutiply_resp("multiple wait", timeout=0.08)
    except TimeoutError:
        await bot.send("result=expired")
    else:
        raise AssertionError("multiple wait must raise on timeout")


@sdk.on_fullmatch("survey", block=True)
async def survey(ctx: Context, ev: Event):
    assert ctx.mode == "in_process" and ctx.ev is ev
    assert await ctx.send_option("options", ["orange", "violet"]) is None
    answer = await ctx.receive_resp("next color", timeout=8)
    assert isinstance(answer, Event) and answer.msg_id != ev.msg_id
    assert ctx.ev is ev and answer.user_id == ev.user_id
    assert answer.bot_id == ctx.bot_id and answer.bot_self_id == ctx.bot_self_id
    assert answer.user_pm == ev.user_pm
    assert await ctx.receive_resp("last color", timeout=0.1) is None
    await ctx.send("survey=" + answer.text)


@service.on_fullmatch("overlap", prefix=False, block=False)
async def collect(bot, ev):
    response = await bot.receive_mutiply_resp("multiple", timeout=8)
    await bot.send("multi=" + response.text)


@service.on_command("overlap", prefix=False, block=False)
async def select(bot, ev):
    response = await bot.receive_resp("single", timeout=8)
    assert response is bot.ev and response.user_id == ev.user_id
    await bot.target_send("single=" + response.text, "direct", ev.user_id)


@service.on_fullmatch("duplicate", prefix=False, block=False)
async def displaced(bot, ev):
    assert await bot.receive_resp("earlier", timeout=0.4) is None


@service.on_command("duplicate", prefix=False, block=False)
async def latest(bot, ev):
    answer = await bot.receive_resp("later", timeout=8)
    await bot.send("latest=" + answer.text)


@service.on_fullmatch("cancel", prefix=False, block=False)
async def cancelled(bot, ev):
    import asyncio

    asyncio.current_task().cancel()
    await asyncio.sleep(0)


@service.on_command("cancel", prefix=False, block=False)
async def independent(bot, ev):
    await bot.send("still active")


@service.on_fullmatch("traffic", prefix=False)
async def traffic(bot, ev):
    from gsuid_core.global_val import bot_traffic

    snapshot = bot_traffic.copy()
    assert snapshot["max_qps"] >= 2 and snapshot["max_runtime_func"]
    assert snapshot["total_time"] >= snapshot["max_time"] >= snapshot["max_runtime"] > 0
    await bot.send(f"active={snapshot['req']} completed={snapshot['total_count']}")


@service.on_fullmatch("plugin-error", prefix=False, block=False)
async def unimplemented(bot, ev):
    raise NotImplementedError("plugin feature unavailable")


@service.on_command("plugin-error", prefix=False, block=False)
async def peer(bot, ev):
    import asyncio

    await asyncio.sleep(0.01)
    await bot.send("peer delivered")


@service.on_fullmatch("replaced", prefix=False, block=True)
async def replaced(bot, ev):
    await bot.send("copied trigger")


@service.on_keyword("replaced", prefix=False)
async def later_keyword(bot, ev):
    await bot.send("keyword ran")


service.TL["fullmatch"]["replaced"] = copy(service.TL["fullmatch"]["replaced"])
reset_trigger_index()
