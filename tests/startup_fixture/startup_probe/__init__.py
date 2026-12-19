import asyncio
import json
from pathlib import Path

from gsuid_core.aps import scheduler, start_scheduler
from gsuid_core.data_store import get_res_path
from gsuid_core.server import on_core_shutdown, on_core_start, on_core_start_before
from gsuid_core.startup_info import CoreStartupInfo, core_startup_info
from gsuid_core.supervisor import is_supervised

assert isinstance(core_startup_info, CoreStartupInfo)
assert core_startup_info.duration is None and CoreStartupInfo().duration is None
assert not is_supervised()

directory = get_res_path("startup_probe")
finished = asyncio.Event()
cancel = (Path(__file__).parent / "cancel-on-start").is_file()
peer_ready = asyncio.Event()


def record(label):
    duration = core_startup_info.duration
    assert isinstance(duration, float) and duration >= 0 and round(duration, 2) == duration
    with (directory / "order.jsonl").open("a", encoding="utf8") as stream:
        stream.write(json.dumps([label, scheduler.running]) + "\n")


@on_core_start_before(None, -1)
async def before():
    record("before")


assert on_core_start_before(before, 4) is before


@on_core_start_before(priority=1)
def sync_before():
    record("sync")


@on_core_start_before(priority=5)
async def start_early():
    if (Path(__file__).parent / "manual-start").is_file():
        await start_scheduler()
        record("manually started")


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
