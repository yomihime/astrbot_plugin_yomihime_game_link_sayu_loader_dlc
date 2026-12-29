"""An unmodified SDK consumer, used with a local and with a separate provider."""

import asyncio

from gscore_sdk import Context, Event, Plugin
from gscore_sdk.runtime import RpcChannelClosedError, RpcRemoteError

app = Plugin("Reader")
interruptions = 0


@app.on_command("find")
async def find(ctx: Context, ev: Event):
    result = await ctx.call_service("Notebook", "lookup", {"terms": [ev.text], "scale": 1.5})
    await ctx.send(await ctx.call_service("Notebook", "describe", {"result": result}))


@app.on_fullmatch(["blocked", "write", "probe", "cached", "broken", "hold"])
async def restricted(ctx: Context, ev: Event):
    global interruptions
    try:
        if ev.command == "probe":
            await ctx.call_service("Notebook", "lookup", {"terms": [], "scale": 1})
            result = "connected"
        else:
            result = await ctx.call_service("Notebook", ev.command, {})
    except RpcChannelClosedError:
        if ev.command == "hold":
            interruptions += 1
            return
        result = "not connected"
    except RpcRemoteError as error:
        assert "private provider detail" not in str(error)
        result = error.error_type
    await ctx.send(result)


@app.on_fullmatch(["cancel", "cancel-hold"])
async def cancel(ctx: Context, ev: Event):
    try:
        if ev.command == "cancel-hold":
            await asyncio.wait_for(ctx.call_service("Notebook", "hold", {}), 0.25)
        else:
            async with asyncio.timeout(0.02):
                await ctx.call_service("Notebook", "slow", {})
    except TimeoutError:
        result = await ctx.call_service("Notebook", "lookup", {"terms": [], "scale": 1})
        await ctx.send(f"cancelled {result['weight']}")


@app.on_fullmatch("interruptions")
async def report(ctx: Context, ev: Event):
    await ctx.send(str(interruptions))
