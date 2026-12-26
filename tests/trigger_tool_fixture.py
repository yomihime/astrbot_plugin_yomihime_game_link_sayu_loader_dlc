"""A local plugin exporting commands, a guarded tool and a registration hook."""

from gsuid_core.ai_core.register import ai_tools, on_ai_register
from gsuid_core.ai_core.trigger_bridge import ai_return
from gsuid_core.sv import SV

public = SV("tools")
restricted = SV("edit", pm=3)
calls = []


@on_ai_register
async def ready():
    calls.append("ready")


@ai_tools
async def local_words(text: str) -> str:
    """Normalize a label."""
    return text.strip().upper()


@public.on_command(
    ("show", "show all"), to_ai="Show a label.", covers=["labels"], aliases=["labels·show"]
)
async def show_label(bot, ev):
    calls.append([ev.user_id, ev.command, ev.text, ev.at, ev.user_pm])
    ai_return("collected")
    await bot.send(f"{ev.command}|{ev.text}")


@restricted.on_fullmatch("replace", to_ai="Replace a label.")
async def replace_label(bot, ev):
    calls.append("changed")
    await bot.send("replaced")


@public.on_regex(r"item=(?P<item>\w+)", to_ai="Identify an item.", background=True)
async def identify_item(bot, ev):
    calls.append([list(ev.regex_group), ev.regex_dict])
    await bot.send(ev.regex_dict["item"])
