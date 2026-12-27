"""An ordinary in-process SDK plugin. Both hosts import this same file."""

from base64 import b64decode

from gscore_sdk import (
    ConfigField, Context, Event, MessageSegment, Plugin, TypedConfig, meta_service,
)
from gscore_sdk.runtime import RpcChannelClosedError
from gsuid_core.data_store import get_res_path
from gsuid_core.runtime_bridge.caller_resolve import resolve_caller_plugin_name
from gsuid_core.utils.database.base_models import BaseModel, Push, with_read_session, with_session
from sqlalchemy import Column, Integer, String, Table, func, select
from sqlmodel import Field

app = Plugin("SdkProbe", prefix=["zz"], alias=["sdk-probe"])
db = app.database()
hits = Table("hits", db.metadata, Column("actor", String), Column("value", Integer))


class Alerts(db.make_base_model(Push), table=True):
    uid: str | None = None


class Bookmark(db.make_base_model(BaseModel), table=True):
    uid: str = Field(index=True)
    chapter: int

    @classmethod
    @with_session
    async def save(cls, session, user_id, bot_id, uid, chapter):
        session.add(cls(user_id=user_id, bot_id=bot_id, uid=uid, chapter=chapter))

    @classmethod
    @with_read_session
    async def read(cls, session, user_id, bot_id, uid):
        return await session.scalar(select(cls.chapter).where(cls.uid == uid))


cfg = app.attach_config(TypedConfig(
    app.name, {"step": ConfigField("Step", "", 2)},
    config_name="SdkCounts", path=get_res_path(app.name) / "counts.json",
))
owner = resolve_caller_plugin_name()
events = []
contexts = []
pixel = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUB"
    "AScY42YAAAAASUVORK5CYII="
)


@app.on_start_before
async def prepare():
    await db.init()
    await db.create_tables()
    events.append("before")


@app.on_start
async def opened():
    events.append("started")


@app.on_shutdown
async def closed():
    events.append("closed")


@app.cron("tick", "interval", hours=2)
async def tick():
    events.append("tick")


@app.meta_service("record")
async def record(actor: str, step: int):
    """Increment a counter in the plugin's own database."""
    async with db.write_session() as session:
        await session.execute(hits.insert().values(actor=actor, value=step))
    async with db.read_session() as session:
        return await session.scalar(select(func.sum(hits.c.value)).where(hits.c.actor == actor))


@meta_service("Formatter", "render")
async def render(value):
    return f"value={value}"


@app.on_command(["count", "add"], sv_name="Counter", block=True)
async def count(ctx: Context, ev: Event):
    assert ctx.ev is ev and isinstance(ev, Event) and ctx.invoke_id == ev.task_id
    contexts.append(ctx)
    value = await ctx.call_service(app.name, "record", {"actor": ev.user_id, "step": cfg.get("step")})
    line = await ctx.call_service("Formatter", "render", {"value": value})
    try:
        await ctx.call_service("Unknown", "test", {})
    except RpcChannelClosedError as exc:
        missing = str(exc)
    else:
        raise AssertionError("unknown service was accepted")
    events.append([
        ctx.mode, ctx.bot_id, ctx.bot_self_id, ctx.session_id, ev.user_pm, ev.command, ev.text, line, missing,
    ])
    resource = await ctx.rm.aregister(pixel)
    assert await ctx.rm.ahas(resource)
    assert await ctx.rm.apeek(resource) == pixel
    await ctx.send([MessageSegment.text(line), MessageSegment.image(await ctx.rm.get(resource))])


@app.on_fullmatch("quote")
async def quote(ctx: Context, ev: Event):
    events.append([ctx.mode, ev.group_id, ev.user_id])
    await ctx.reply("complete")
