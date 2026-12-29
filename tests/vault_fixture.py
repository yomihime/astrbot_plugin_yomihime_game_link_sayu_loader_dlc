"""Private account operation exercising the ordinary MCP credential methods."""

from gsuid_core.ai_core.mcp.credential_store import MCPUserCredential, resolve_user_creds
from gsuid_core.sv import SV


sv = SV("Vault")
SERVICE = "fixture"


@sv.on_fullmatch("bind", prefix=False)
async def bind(bot, ev):
    await MCPUserCredential.upsert_row(
        config_id=SERVICE, bot_id=ev.bot_id, user_id=ev.user_id,
        creds={"fixture": ev.user_id}, bound_via="chat", bound_at=100.0, last_ok_at=102.0,
    )
    await bot.send("saved")


@sv.on_fullmatch("read", prefix=False)
async def read(bot, ev):
    values, _ = await resolve_user_creds(SERVICE, ev.bot_id, ev.user_id)
    await bot.send("own" if values == {"fixture": ev.user_id} else "missing")


@sv.on_fullmatch("forget", prefix=False)
async def forget(bot, ev):
    changed = await MCPUserCredential.delete_row(SERVICE, ev.bot_id, ev.user_id)
    await bot.send("removed" if changed else "absent")
