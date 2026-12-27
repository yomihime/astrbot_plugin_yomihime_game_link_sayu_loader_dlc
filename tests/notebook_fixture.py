"""A plugin with one private command and several non-command services."""

import asyncio

from gscore_sdk import Context, Event, Plugin, meta_service
from gsuid_core.utils.api.utils import cache_data
from sqlalchemy import Column, String, Table, select

app = Plugin("Notebook")
db = app.database()
rows = Table("notes", db.metadata, Column("word", String))


@app.on_start_before
async def open_database():
    await db.init()
    await db.create_tables()


@app.on_command("save")
async def save(ctx: Context, ev: Event):
    async with db.write_session() as session:
        await session.execute(rows.insert().values(word=ev.text))
    await ctx.send("saved")


@app.meta_service("lookup")
async def lookup(terms, scale):
    async with db.read_session() as session:
        words = list(await session.scalars(select(rows.c.word).where(rows.c.word.in_(terms))))
    return {"words": sorted(words), "weight": len(words) * scale, "meta": [bool(words), None]}


@meta_service("Notebook", "describe")
async def describe(result):
    present, extra = result["meta"]
    assert type(present) is bool and extra is None
    return f"{','.join(result['words']) or '-'} ({result['weight']})"


@app.meta_service("blocked")
async def blocked():
    return "private"


@cache_data
async def cached_word(word):
    result = await lookup([word], 1)
    return ",".join(result["words"]) or "-"


@app.meta_service("cached")
async def cached():
    return await cached_word("red")


@app.meta_service("broken")
async def broken():
    raise LookupError("private provider detail")


@app.meta_service("slow")
async def slow():
    await asyncio.sleep(0.15)
    return "late"


@app.meta_service("hold")
async def hold():
    await asyncio.Event().wait()


@app.meta_service("write")
async def write():
    async with db.write_session() as session:
        await session.execute(rows.insert().values(word="unexpected"))
    return "unexpected"
