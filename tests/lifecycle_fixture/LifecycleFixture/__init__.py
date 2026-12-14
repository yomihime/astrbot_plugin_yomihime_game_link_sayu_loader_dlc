"""Executed unchanged in isolated native and Loader processes."""
from contextlib import asynccontextmanager
import asyncio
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
from gsuid_core.bot import Bot, BotConnectionState, RecallCapabilityState
from gsuid_core.models import Event
from gsuid_core.sv import SL, SV, config_sv, core_config, modify_func
from gsuid_core.trigger import registry_version, bump_registry_version
from gsuid_core.trigger_index import TriggerIndex, get_trigger_index, reset_trigger_index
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


async def dispatch_contract():
    service = SV("Dispatch fixture")
    assert service.is_initialized and SL.get_lst[service.name] is service
    assert config_sv == core_config.get_config("sv")
    before = get_trigger_index()
    assert before is get_trigger_index()

    @service.on_prefix(keyword="item", prefix=False)
    @service.on_fullmatch(keyword="item", prefix=False, to_me=True)
    async def handler(bot, event):
        return event.raw_text

    first = get_trigger_index()
    assert first is not before and first.version == before.version + 2
    original = service.TL["prefix"]["item"]
    assert first.owner_of(original) is service and before.owner_of(original) is None
    assert TriggerIndex().owner_of(original) is service
    assert original.func.__wrapped__ is handler.__wrapped__
    event = Event(raw_text="item", bot_id="local", real_bot_id="wire", bot_self_id="receiver",
                  user_type="group", user_id="actor", group_id="room")
    outputs = []

    class Adapter:
        async def ban(self, *args):
            outputs.append(["ban", *args])

        async def unsend(self, *args):
            outputs.append(["unsend", *args])

    bot = Bot(Adapter(), event)
    candidates = []
    for directed in (False, True):
        event.is_tome = directed
        candidates.append([t.type for t in first.candidates(event) if first.owner_of(t) is service])
    assert candidates == [["prefix"], ["fullmatch", "prefix"]]
    assert await original.func(bot, event) == await handler(bot, event) == "item"

    @service.on_prefix("item", prefix=False)
    async def replacement(bot, event):
        raise ValueError("synthetic callback failure")

    second = get_trigger_index()
    assert second.version == first.version + 1 and second.owner_of(original) is None
    assert first.owner_of(original) is service
    assert await service.TL["prefix"]["item"].func(bot, event) is None
    try:
        await replacement(bot, event)
    except ValueError:
        pass
    else:
        raise AssertionError("the decorator return must propagate callback failures")
    reset_trigger_index()
    fresh = get_trigger_index()
    assert fresh is not second and fresh.version == second.version
    bump_registry_version()
    assert get_trigger_index().version == registry_version() == fresh.version + 1
    version = registry_version()
    service.on_command(keyword=("one", "one", "two"), prefix=False)(handler)
    service.on_keyword(keyword="part", prefix=False)(handler)
    service.on_suffix(keyword="end", prefix=False)(handler)
    service.on_regex(keyword="^pattern", prefix=False)(handler)
    service.on_message(unique_id="")(handler)
    service.on_meta(event_name="user_join_group")(handler)
    service.on_file(file_type="txt")(handler)
    assert registry_version() == version + 9
    assert list(service.TL["command"]) == ["one", "two"]
    assert list(service.TL["message"]) == [""]
    assert all(get_trigger_index().owner_of(t) is service
               for bucket in service.TL.values() for t in bucket.values())

    @modify_func
    async def cancelled(bot, event):
        raise asyncio.CancelledError

    try:
        await cancelled(bot, event)
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("cancellation was swallowed")
    assert bot.reset_text_stream() is None
    assert bot.enqueue_text_delta("part") is None
    assert await bot.flush_text_delta() is None
    suffix = bot.take_unsent_suffix("partial")
    assert suffix == "partial"
    assert bot.discard_streamed_preview("part") is None
    assert await bot.commit_streamed_history(suffix, {"example": True}) is None
    await bot.ban(7, "room", 30, target_id="ignored")
    await bot.unsend([2, "three"])
    await bot.unsend("other", "channel", "destination")
    await bot.unsend(None)
    event.user_type = "direct"
    await bot.unsend(4)
    event.task_event = asyncio.Event()
    await bot.unsend("ignored")
    await bot.ban("actor", "room", 5)
    assert len(outputs) == 4
    return [candidates, outputs, suffix, list(BotConnectionState), list(RecallCapabilityState)]


@on_core_start
async def started():
    from gsuid_core.supervisor import RESTART_EXIT_CODE, is_supervised, normalize_exit_code, should_respawn

    assert is_supervised()
    assert normalize_exit_code(-9) == 137 and normalize_exit_code(7) == 7
    assert RESTART_EXIT_CODE == 51 and should_respawn(51, False)
    assert not should_respawn(51, True) and not should_respawn(0, False)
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
        observe("ready", await dispatch_contract())


@on_core_shutdown
async def stopped():
    observe("stopped")
    # Leave the scheduler-initiated restart in progress while startup returns.
    await asyncio.sleep(0.2)
