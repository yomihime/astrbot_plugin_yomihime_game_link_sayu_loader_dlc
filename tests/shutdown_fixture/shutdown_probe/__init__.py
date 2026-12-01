import asyncio
import json

from apscheduler.events import EVENT_SCHEDULER_SHUTDOWN
from gsuid_core.aps import scheduler
from gsuid_core.data_store import get_res_path
from gsuid_core.server import on_core_shutdown, on_core_start_before
from gsuid_core.shutdown import shutdown_event

trace = get_res_path("shutdown_probe") / "shutdown-trace.jsonl"


def observe(phase):
    with trace.open("a", encoding="utf8") as output:
        print(json.dumps([phase, shutdown_event.is_set()]), file=output)


observe("import")
scheduler.add_listener(lambda _: observe("scheduler stopped"), EVENT_SCHEDULER_SHUTDOWN)


@on_core_start_before
async def start_waiter():
    global waiter
    entered = asyncio.Event()

    async def wait_for_retirement():
        entered.set()
        await shutdown_event.wait()
        observe("waiter finished")

    waiter = asyncio.create_task(wait_for_retirement())
    await entered.wait()
    observe("startup")


@on_core_shutdown
async def join_waiter():
    observe("shutdown")
    await asyncio.wait_for(waiter, 2)
    observe("joined")
