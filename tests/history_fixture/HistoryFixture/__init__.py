"""Exercise the plugin-facing history cache with a real event and database."""

import asyncio

from sqlalchemy.exc import IntegrityError

from gsuid_core.message_history import MessageRecord, cache, get_history_manager
from gsuid_core.models import Event
from gsuid_core.sv import SV
from gsuid_core.utils.plugins_config.gs_config import message_cache_config

service = SV("history")
event = Event(bot_id="fixture", bot_self_id="receiver", user_type="direct", user_id="owner")
session = event.session_id
segments = [{"type": "text", "data": "sample"}, {"type": "node", "data": [{"type": "text", "data": "inner"}]}]


@service.on_fullmatch("echo", prefix=False)
async def echo(bot, ev):
    await bot.send("reply")


def configure(hours):
    assert message_cache_config.set_config("CacheHours", hours)
    assert cache.cache_hours() == hours and cache.cache_enabled() == bool(hours)


def row(text, timestamp, role="user"):
    sender = {"user_id": "receiver" if role == "assistant" else "owner", "card": "display", "avatar": "icon"}
    record = MessageRecord(role, text, "owner", timestamp=timestamp, metadata={"sender": sender, "msg_id": "test"})
    return cache.payload_from_record(event, record, segments)


async def wait_for_count(size):
    async with asyncio.timeout(8):
        while await cache.cache_size() != size:
            await asyncio.sleep(0.02)


async def exercise(reopen):
    messages = cache.CoreMessageCache
    sessions = cache.CoreMessageCacheSession
    assert cache.cache_enabled() == reopen
    cache.bind_loop(asyncio.get_running_loop())
    if not reopen:
        cache.enqueue(row("off", 1))
        assert await cache.cache_size() == 0
        configure(1)
        manager = get_history_manager()
        manager.add_message(event, "user", "captured", segments=segments)
        cache.enqueue(row("queued", 2))
        await wait_for_count(2)
        head = await cache.query_messages(session, 2)
        assert {item["content"] for item in head} == {"captured", "queued"}
        assert all(item["segments"] == segments for item in head)
        assert await messages.clear_all() == 2 and not await cache.query_session_stats()
        assert len(row("x" * 20100, 1)["content"]) == 20000
        await messages.batch_insert([row("first", 10), row("second", 20), row("third", 20, "assistant")])
        try:
            await messages.batch_insert([dict(row("duplicate", 30), id=1), dict(row("duplicate", 40), id=1)])
        except IntegrityError:
            pass
        else:
            raise AssertionError("duplicate message keys accepted")
        assert await cache.cache_size() == 3
        await messages.batch_insert([dict(row("expired", 50), created_at=1)])
        assert await cache.purge_expired() == 1
        assert await cache.cache_size() == 3
    page = await cache.query_messages(session, 1)
    assert [item["content"] for item in page] == ["second", "third"]
    assert page[-1]["user_id"] == "receiver" and page[-1]["user_name"] == "display"
    older = await cache.query_messages(session, 1, before=page[0]["timestamp"])
    assert [item["content"] for item in older] == ["first"]
    latest = await cache.fetch_latest_rows([session, "absent"])
    assert latest[session].to_chat_message() == page[-1]
    row_id = latest[session].id
    exact = await messages.select_by_id(session, row_id)
    assert exact is not None and exact.to_chat_message() == page[-1]
    assert await messages.select_by_id("absent", row_id) is None
    assert await messages.select_by_id(session, -1) is None
    await sessions.rebuild()
    summary = await cache.query_session_stats([session])
    assert summary == {session: {"count": 3, "last_time": 20}}
    assert not await cache.query_session_stats(["absent"])
    if reopen:
        configure(0)
        assert not await cache.purge_expired()
        assert await cache.cache_size() == 3
        configure(1)
        assert await messages.clear_all() == 3 and await cache.cache_size() == 0
    return dict(page=page, older=older, summary=summary, size=await cache.cache_size())
