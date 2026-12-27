"""One in-process SDK plugin shared by both sides of the trigger comparison."""

import asyncio

from gscore_sdk import Context, Event, Plugin

app = Plugin("SdkProbe", prefix=["zz"], force_prefix=["!"], pm=3, area="GROUP")
events = []
replayed = []


async def emit(label, ctx: Context, ev: Event):
    assert ctx.ev is ev and ctx.invoke_id == ev.task_id and ev.task_id
    events.append({
        "handler": label, "message": ev.msg_id, "session": ctx.session_id, "actor": ev.user_id,
        "pm": ev.user_pm, "directed": ev.is_tome, "command": ev.command,
        "raw": ev.raw_text, "text": ev.text, "groups": ev.regex_group, "named": ev.regex_dict,
        "file": [ev.file_name, ev.file_type, ev.file], "meta": [ev.meta_event_type, ev.meta_event_data],
    })
    await ctx.send(label)
    return label


@app.on_message(unique_id="observer")
async def observe(ctx, ev):
    await emit("observer", ctx, ev)
    ev.text = "private to observer"


@app.on_prefix(["read", "reader", "查A"])
async def read(ctx, ev):
    await emit("prefix-" + ev.command, ctx, ev)


@app.on_prefix("ask", to_me=True, prefix="?", sv_name="Directed")
async def directed(ctx, ev):
    await emit("directed", ctx, ev)


@app.on_suffix("done")
async def end(ctx, ev):
    if "slow" in ev.raw_text:
        await asyncio.sleep(0.1)
    await emit("suffix", ctx, ev)


@app.on_keyword("tag")
async def original(ctx, ev):
    return await emit("original", ctx, ev)


@app.on_keyword("tag")
async def replacement(ctx, ev):
    return await emit("replacement", ctx, ev)


@app.on_regex(r"code=(?P<id>\d+)(?:-(\w+))?")
async def code(ctx, ev):
    await emit("regex", ctx, ev)


@app.on_file("txt")
async def document(ctx, ev):
    await emit("file", ctx, ev)


@app.on_meta("poke", block=True)
async def poke(ctx, ev):
    await emit("poke", ctx, ev)


@app.on_meta("poke", sv_name="Later")
async def later(ctx, ev):
    await emit("later", ctx, ev)


@app.on_fullmatch("read tag", block=True)
async def stop(ctx, ev):
    await emit("stop", ctx, ev)


@app.on_fullmatch("replay")
async def replay(ctx, ev):
    # Registration replaces the host route, while both SDK IDs remain callable.
    for sv in app.build_catalog().svs:
        for spec in sv.triggers:
            if spec.type == "keyword":
                result = await app.dispatch_trigger(spec.trigger_id, ctx, ev)
                replayed.append((spec.trigger_id, result))
    try:
        await app.dispatch_trigger("missing", ctx, ev)
    except KeyError as error:
        replayed.append(("missing", str(error)))
