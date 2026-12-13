from gsuid_core.sv import Plugins, SV

plugin = Plugins(
    "routing_probe", prefix=["old"], force_prefix=["forced"], alias=["DeclaredAlias"]
)
a = SV("a", priority=9)
b = SV("b", priority=4)


@a.on_fullmatch("early", aliases=["tool_alias"])
async def early(bot, event):
    await bot.send("early")


@a.on_fullmatch("race", block=True)
async def a_race(bot, event):
    await bot.send("A")


@a.on_fullmatch("inter", block=True, prefix=False)
async def inter(bot, event):
    await bot.send("A")


@b.on_fullmatch("race", block=True)
async def b_race(bot, event):
    await bot.send("B")


@a.on_fullmatch("bare", prefix=False)
async def bare(bot, event):
    await bot.send("bare")


def late(word):
    @a.on_fullmatch(word, aliases=["tool_alias"])
    async def show(bot, event):
        await bot.send(word)


def extra_service():
    return SV("additional")


def competing_triggers():
    first, second = SV("tie-first"), SV("tie-second")

    def marker(label):
        async def send(bot, event):
            await bot.send(label)

        return send

    second.on_fullmatch("tied services", block=True, prefix=False)(marker("second"))
    first.on_fullmatch("tied services", block=True, prefix=False)(marker("first"))
    first.on_suffix("overlap", block=True, prefix=False)(marker("suffix"))
    first.on_prefix("overlap", block=True, prefix=False)(marker("prefix"))
    first.on_regex("(", prefix=False)(marker("malformed"))
