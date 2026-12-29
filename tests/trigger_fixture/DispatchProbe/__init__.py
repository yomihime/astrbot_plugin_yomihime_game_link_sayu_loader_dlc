"""Overlapping service declarations and a listener that edits a future callback."""

from gsuid_core.sv import Plugins, SV


owner = Plugins(
    "DispatchProbe", prefix=["p", "pp"], force_prefix=["!"], allow_empty_prefix=True,
    black_list=["denied"], white_list=["reader", "room"], bot_black_list=["muted"],
    bot_white_list=["receiver", "muted"],
)
later = SV("later", priority=7)
first = SV("first", priority=2)
moderated = SV("moderated", priority=1, pm=2, area="GROUP", black_list=["blocked"], white_list=["room"])
direct = SV("direct", priority=1, area="DIRECT")
observed = []

try:
    first.on_fullmatch("invalid", unknown=True)
except TypeError as exc:
    assert "unknown" in str(exc)
else:
    raise AssertionError("unknown option silently accepted")


def report(label):
    async def callback(bot, event):
        assert event is bot.ev and event.task_id
        observed.append((label, event.command, event.text, event.regex_group, event.regex_dict, event.user_pm))
        event.text = "local edit"
        await bot.send(label)

    return callback


@later.on_message("observe", block=True)
async def observe(bot, event):
    await report("listen")(bot, event)
    if event.raw_text == "switch":
        first.TL["fullmatch"]["switch"].func = report("replacement")


first.on_message("observe-first")(report("passive"))
first.on_fullmatch("switch", prefix=False)(report("original"))
first.on_fullmatch("read")(report("full"))
first.on_command(("re", "read"))(report("command"))
first.on_prefix("re")(report("prefix"))
first.on_suffix("ad")(report("suffix"))
first.on_regex(r"^(?P<stem>p?read)(?: (\d+))?$")(report("regex"))
first.on_keyword("read")(report("keyword"))
first.on_file("json")(report("file"))
first.on_command("图A")(report("mixed"))
later.on_command("read")(report("late"))
first.on_keyword("stop", block=True, prefix=False)(report("stop"))
later.on_keyword("stop", prefix=False)(report("unreachable"))
moderated.on_command("read", to_me=True)(report("owner"))
direct.on_command("read")(report("direct"))
moderated.on_meta(("poke", "user_join_group"), block=True)(report("private-meta"))
later.on_meta("poke")(report("public-meta"))
