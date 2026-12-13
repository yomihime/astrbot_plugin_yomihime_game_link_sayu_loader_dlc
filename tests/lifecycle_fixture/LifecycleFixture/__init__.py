"""Executed unchanged in isolated native and Loader processes."""
from contextlib import asynccontextmanager
import json
import os

from fastapi import APIRouter
from gsuid_core.app_life import app
from gsuid_core.web_app import app as alias
from gsuid_core.aps import scheduler
from gsuid_core.buildin_plugins.core_command.core_restart.restart import (
    filter_restart_timestamps, parse_restart_timestamps, record_restart_and_allow, restart_genshinuid,
)
from gsuid_core.data_store import get_res_path
from gsuid_core.server import on_core_start, on_core_shutdown
from gsuid_core.sv import SV
from gsuid_core.utils.database import models

assert alias is app
ROOT = get_res_path("fixture")
LOG = ROOT / "events.jsonl"


def observe(kind, value=None):
    with LOG.open("a", encoding="utf-8") as output:
        output.write(json.dumps([kind, value, os.getpid()]) + "\n")


@asynccontextmanager
async def router_lifetime(app):
    observe("router-open")
    try:
        yield
    finally:
        observe("router-close")


app.include_router(APIRouter(lifespan=router_lifetime))


@SV("Lifecycle fixture").on_fullmatch("recycle", prefix=False)
async def user_request(bot, ev):
    # The Loader probe calls this only under an ordinary chat identity.
    observe("user-request")
    await restart_genshinuid(event=ev, is_send=False)


async def renew():
    observe("scheduled")
    await restart_genshinuid(is_send=False)
    observe("returned")


@on_core_start
async def started():
    prior = LOG.read_text(encoding="utf-8").splitlines() if LOG.exists() else []
    count = sum(json.loads(line)[0] == "started" for line in prior)
    names = ("GsBind", "GsUser", "GsUID", "GsPush", "GsCache")
    linked = [getattr(models, name).__name__ for name in names]
    assert all(getattr(models, name) is getattr(models, name) for name in names)
    assert not hasattr(models, "MissingFixtureTable")
    observe("started", linked)
    if count == 0:
        times = parse_restart_timestamps('[false, 1, 2, "old", 59, 60, 61]')
        limiter = ROOT / "limits.json"
        answers = [record_restart_and_allow(limiter, t) for t in [1] * 9 + [61]]
        assert answers == [True] * 8 + [False, True]
        observe("guard", [filter_restart_timestamps(times, 61), answers])
        await restart_genshinuid(is_send=False)
        observe("returned")
    elif count == 1:
        scheduler.add_job(renew, "date", id="renew")
    else:
        observe("ready")


@on_core_shutdown
async def stopped():
    observe("stopped")
