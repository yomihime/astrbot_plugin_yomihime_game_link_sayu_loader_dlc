"""Self-owned GsCore service used with a synthetic direct adapter."""

from gsuid_core.sv import SV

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
