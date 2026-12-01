import asyncio
import json
from pathlib import Path

from gsuid_core.aps import scheduler
from gsuid_core.data_store import get_res_path
from gsuid_core.server import on_core_shutdown, on_core_start, on_core_start_before

directory = get_res_path("startup_probe")
finished = asyncio.Event()
cancel = (Path(__file__).parent / "cancel-on-start").is_file()
peer_ready = asyncio.Event()


def record(label):
    with (directory / "order.jsonl").open("a", encoding="utf8") as stream:
        stream.write(json.dumps([label, scheduler.running]) + "\n")


@on_core_start_before
async def before():
    record("before")


@on_core_start
async def peer():
    if cancel:
        peer_ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            record("peer cancelled")


@on_core_start
async def ordinary():
    record("start")
    await asyncio.sleep(0.03)
    if cancel:
        await peer_ready.wait()
        raise asyncio.CancelledError
    finished.set()
    record("ordinary finished")


@on_core_shutdown
async def shutdown():
    record("shutdown")
