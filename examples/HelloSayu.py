"""A standalone GsCore plugin for the first private command."""

from gsuid_core.sv import Plugins, SV

Plugins(name="HelloSayu")
greeting = SV("早柚问候")


@greeting.on_fullmatch("你好早柚")
async def hello(bot, event):
    await bot.send("你好！早柚已收到你的消息。")
