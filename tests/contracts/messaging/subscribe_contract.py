"""Exercise subscription persistence against the native reference and the private worker."""

import argparse
import asyncio
from contextlib import contextmanager, nullcontext
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from build_local import worker_archive  # noqa: E402
from sayu_build.environments import selected  # noqa: E402
from contracts.support.reference import COMMIT as REFERENCE_COMMIT, REFERENCE, copy_reference, MANIFEST_BLOBS  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402


def event(kind, group="room"):
    return SimpleNamespace(
        user_id="actor",
        bot_id="adapter",
        bot_self_id="self",
        WS_BOT_ID="ws",
        user_type=kind,
        group_id=group,
        msg_id="m",
    )


async def rollback_cases(manager, phase):
    from sqlalchemy import delete
    from gsuid_core.utils.database.base_models import with_session
    from gsuid_core.utils.database.models import Subscribe

    @with_session
    async def aborted(_, session, task, begin):
        if begin:
            # A write starts SQLite's outer transaction before the nested call.
            await session.execute(delete(Subscribe).where(Subscribe.task_name == "absent"))
        await manager.add_subscribe("single", task, event("direct"), uid="x")
        raise ValueError("aborted")

    if phase == "write":
        for task, begin in (("first_savepoint", False), ("rollback", True)):
            try:
                await aborted(None, task, begin)
            except ValueError as exc:
                assert str(exc) == "aborted"
            else:
                raise AssertionError("outer operation succeeded")
    assert not await manager.get_subscribe("rollback")
    # Compare the first released SQLite savepoint separately. It may
    # survive the outer exception when the driver has not begun a transaction.
    return len(await manager.get_subscribe("first_savepoint"))


async def callback_cases(manager):
    rows = [event(kind) for kind in ("direct", "group", "group", "direct", "direct")]
    for row, value in zip(rows, ("one", "two", "three", "", "four")):
        row.key = value
    order = []

    def callback(value):
        order.append("begin:" + value)

        async def finish():
            await asyncio.sleep(0)
            order.append("end:" + value)
            return "失败" if value == "two" else value

        return finish()

    private, groups = await manager.muti_task(rows, callback, attr="key")
    assert private["ws_actor"]["event"] is rows[0]
    assert groups["ws_room"]["event"] is rows[1]
    assert private["ws_actor"]["im"] == ["one", "four"]
    group = groups["ws_room"]
    assert [group["success"], group["fail"]] == [1, 1]
    assert order == [stage + key for key in ("one", "two", "three", "four")
                     for stage in ("begin:", "end:")]
    for failure in (ValueError, asyncio.CancelledError):
        calls = []

        async def stop(value):
            calls.append(value)
            if value == "two":
                raise failure("fixture")
            return value

        try:
            await manager.muti_task(rows, stop, attr="key")
        except failure:
            assert calls == ["one", "two"]
        else:
            raise AssertionError("subscription callback failure was swallowed")
    return {"order": order, "private": private["ws_actor"]["im"],
            "fragments": [[m.type, m.data] for m in group["push_message"]]}


async def cases(manager, phase):
    group = event("group")
    direct = event("direct", None)
    if phase == "write":
        await manager.add_subscribe("session", "test", group, "first", "1", "data")
        await manager.add_subscribe("session", "test", group, "second", "1")
        await manager.add_subscribe("single", "test", direct, uid="2")
        await manager.add_subscribe("single", "remove", direct)
        await manager.update_subscribe_message(
            "session", "test", group, "final", uid="1"
        )
        await manager.update_subscribe_data(
            "single", "test", direct, "payload", uid="2"
        )
        await manager.delete_subscribe("single", "remove", direct)
    rows = await manager.get_subscribe("test")

    async def task(uid):
        return "失败" if uid == "1" else "ok"

    priv, groups = await manager.muti_task(rows, task)
    return {
        "rows": [[r.uid, r.extra_message, r.extra_data] for r in rows],
        "removed": len(await manager.get_subscribe("remove")),
        "first_savepoint": await rollback_cases(manager, phase),
        "filtered": len(
            await manager.get_subscribe(
                "test", "actor", "adapter", "group", uid="1", WS_BOT_ID="ws"
            )
        ),
        "by_uid": sorted(await manager._to_dict(rows)),
        "callback": await callback_cases(manager),
        "private": {key: value["im"] for key, value in priv.items()},
        "groups": {
            key: [
                v["success"],
                v["fail"],
                [(m.type, m.data) for m in v["push_message"]],
            ]
            for key, v in groups.items()
        },
    }


async def command_changes(manager, *, native):
    """Use a real command callback, including the ORM's budgeted write task."""
    name = "receiver"
    observations = []

    async def change(ev):
        await manager.add_subscribe("single", name, ev, "added", uid="x")
        await manager.update_subscribe_message("single", name, ev, "updated", uid="x")
        if not native:
            from copy import deepcopy
            from contracts.storage.orm_retention_contract import raises
            from port_errors import Unsupported

            foreign = deepcopy(ev)
            foreign.user_id = "other"
            with raises(Unsupported):
                await manager.delete_subscribe("single", name, foreign, uid="x")
            with raises(Unsupported):
                await asyncio.create_task(manager.delete_subscribe("single", name, ev, uid="x"))
        await manager.update_subscribe_data("single", name, ev, "data", uid="x")
        row, = await manager.get_subscribe(name)
        observations.append([row.uid, row.extra_message, row.extra_data, row.msg_id])
        await manager.delete_subscribe("single", name, ev, uid="x")
        assert not await manager.get_subscribe(name)

    if native:
        ev = event("direct", None)
        ev.WS_BOT_ID = ""
        await change(ev)
    else:
        from gsuid_core.sv import SV
        from sayu_api.delivery import delivery_scope
        from sayu_compat import dispatch

        @SV("command subscriptions").on_fullmatch("receiver", prefix=False, block=True)
        async def update(bot, ev):
            await change(ev)
            await bot.send("done")

        sender = dict(actor_id="actor", adapter_id="adapter", bot_self_id="self",
                      message_id="m", conversation_kind="direct")
        request = dict(event=sender, capability_id="account", private_image=True,
                       owner_action=True, ordered_reply=True)
        with delivery_scope(SimpleNamespace(OWNER_WRITES=("account",)), request):
            assert await dispatch("receiver", **sender) == [{"text": "done"}]
    assert observations == [["x", "updated", "data", "m"]]
    return observations


async def preferences(manager, phase, *, native):
    from gsuid_core.utils.database.models import Subscribe

    def grant(admin=False):
        if native:
            return nullcontext()
        from plugin_bindings import binding_scope

        return binding_scope("actor", "adapter", True, writable=admin, account_records=True,
                             preferences=True, subscription_event=("self", "m"))

    direct = event("direct", "")
    direct.WS_BOT_ID = ""

    async def provision(ws):
        source = event("direct", "")
        source.WS_BOT_ID = ws
        with grant(admin=True):
            await Subscribe.ensure_owner(source)

    if phase == "write":
        await provision("")
        await asyncio.gather(*(provision("one") for _ in range(5)))
        await provision("two")
        await provision("one")
    with grant():
        owners = await manager.get_subscribe("主人用户")
        connections = [row.WS_BOT_ID for row in owners]
        assert connections == ["one", "two"]
        if phase == "write":
            for value in (7, 8):
                await manager.add_subscribe("single", "local", direct, value, "a")
            await manager.add_subscribe("session", "local", direct, 9, "b")
            await manager.update_subscribe_message("single", "local", direct, "10", uid="a")
            await manager.update_subscribe_data("single", "local", direct, "kept", uid="a")
            await manager.delete_subscribe("single", "local", direct, uid="b")
            target = {k: v for k, v in vars(direct).items() if k != "msg_id"}
            assert await Subscribe.update_data_by_data({"task_name": "local", "uid": "a"}, target) == 0
        rows = await manager.get_subscribe("local")
        saved = [[r.uid, r.extra_message, r.extra_data, r.msg_id] for r in rows]
        assert saved == [["a", "10", "kept", "m"]]
    return dict(connections=connections, saved=saved)


@contextmanager
def connections(native, frames, kind, recipient, receiver, *sockets):
    if native:
        from gsuid_core.gss import gss

        class Sink:
            def __init__(self, socket):
                self.bot_id = socket

            async def target_send(
                self, content, kind, recipient, adapter, receiver, message_id="", at_sender=False,
                sender="", group=None, *args, extra_metadata=None, wait_recall=False,
                auto_decorate=False, **kwargs,
            ):
                parts = content if isinstance(content, list) else [content]
                assert not at_sender and not wait_recall and not auto_decorate
                frames.append([self.bot_id, kind, recipient, [
                    {"type": "text", "data": v} if isinstance(v, str)
                    else {"type": v.type, "data": v.data} for v in parts
                ], dict(adapter=adapter, receiver=receiver, message_id=message_id, sender=sender,
                        group=group, extra_metadata=extra_metadata)])

        assert not gss.active_bot
        try:
            gss.active_bot.update({socket: Sink(socket) for socket in sockets})
            yield
        finally:
            for socket in sockets:
                gss.active_bot.pop(socket)
    else:
        from plugin_subscribe import target_scope, SubscriptionRoute

        def route(socket):
            async def emit(parts, metadata):
                frames.append([socket, kind, recipient, parts, metadata])

            return SubscriptionRoute(socket, socket, receiver, kind, recipient, emit)

        with target_scope(*(route(socket) for socket in sockets)):
            yield


async def broadcast_cases(native, denied=None):
    import pickle
    from typing import Dict, List, get_type_hints
    from gsuid_core.models import Message
    from gsuid_core.subscribe import GroupTask, PrivTask, GsCoreSubscribe, Subscribe
    from gsuid_core.utils.boardcast.models import BoardCastMsg, BoardCastMsgDict
    from gsuid_core.utils.boardcast.send_msg import send_board_cast_msg

    for model in (BoardCastMsg, BoardCastMsgDict, GroupTask, PrivTask, GsCoreSubscribe):
        assert pickle.loads(pickle.dumps(model)) is model
    assert get_type_hints(BoardCastMsg) == dict(bot_id=str, messages=List[Message])
    assert get_type_hints(BoardCastMsgDict) == dict(
        private_msg_dict=Dict[str, List[BoardCastMsg]], group_msg_dict=Dict[str, BoardCastMsg]
    )
    common = dict(event=Subscribe, push_message=List[Message])
    assert get_type_hints(GroupTask) == dict(success=int, fail=int, **common)
    assert get_type_hints(PrivTask) == dict(im=List[str], **common)

    def packet(text):
        return BoardCastMsg(bot_id="adapter", messages=[Message("text", text)])

    private = BoardCastMsgDict(private_msg_dict={"actor": [packet("first"), packet("second")]},
                               group_msg_dict={})
    group = BoardCastMsgDict(private_msg_dict={}, group_msg_dict={"room": packet("third")})
    frames = []
    if not native:
        from plugin_subscribe import SubscriptionRoute, target_scope

        await denied(send_board_cast_msg(private))
        with connections(False, frames, "direct", "actor", "self", "one"):
            await denied(asyncio.create_task(send_board_cast_msg(private)))
            await denied(send_board_cast_msg(dict(private, group_msg_dict=group["group_msg_dict"])))
            for other in (dict(packet("wrong"), bot_id="other"), packet("")):
                await denied(send_board_cast_msg(dict(private, private_msg_dict={"actor": [packet("ok"), other]})))
            assert not frames

        async def reject(parts, metadata):
            raise OSError("adapter refused")

        with target_scope(SubscriptionRoute("one", "one", "self", "direct", "actor", reject)):
            try:
                await send_board_cast_msg(private)
            except OSError as exc:
                assert str(exc) == "adapter refused"
            else:
                raise AssertionError("failed broadcast was acknowledged")
    for kind, recipient, data in (("direct", "actor", private), ("group", "room", group)):
        with connections(native, frames, kind, recipient, "self", "one", "two"):
            assert await send_board_cast_msg(data) is None
    assert [f[3][0]["data"] for f in frames] == ["first", "second"] * 2 + ["third"] * 2
    return frames


async def deliveries(manager, *, native):
    frames = []
    (row,) = await manager.get_subscribe("test", uid="1")
    for kind, recipient in (("group", "room"), ("direct", "actor")):
        with connections(native, frames, kind, recipient, "self", "ws"):
            direct = kind == "direct"
            assert await row.send("plain", force_direct=direct) == 0
            assert await row.send(
                "choose", [["one", "two"], "three"], unsuported_platform=True,
                sep=" / ", command_start_text="!", command_tips="commands", force_direct=direct,
            ) == 0
    assert len(frames) == 4
    assert frames[1][3][-1]["data"] == "\ncommands\n!one / !two / !three"
    return frames


async def history_cases(manager, phase, *, native):
    from gsuid_core.message_history import get_history_manager, MessageRecord, segments_from_messages
    from gsuid_core.message_history.hub import get_history_hub
    from gsuid_core.message_history.link import OutboundBinding, bind_outbound, reset_outbound, current_outbound
    from gsuid_core.models import Event, Message

    source = event("channel", "broadcast")
    source.user_id, source.bot_self_id, source.WS_BOT_ID = "history-user", "0", "expired"
    if phase == "write":
        await manager.add_subscribe("single", "history-target", source, uid="X")
    row, = await manager.get_subscribe("history-target")
    assert row.WS_BOT_ID == ("expired" if phase == "write" else "recent")
    frames = []
    target = native, frames, "channel", "broadcast", "real"
    for sockets in ((), ("unused",)):
        with connections(*target, *sockets):
            assert await row.send("disconnected") == -1
    assert not frames
    ev = Event(**{**vars(source), "bot_self_id": "real", "real_bot_id": "adapter", "WS_BOT_ID": "recent"})
    hm, hub = get_history_manager(), get_history_hub()
    assert not hm.list_sessions()
    hub.bind_loop(asyncio.get_running_loop())
    key, queue = hub.subscribe()
    try:
        rec = hm.add_message(ev, "user", "first message", metadata={"msg_id": "m1"},
                             segments=segments_from_messages([Message("text", "first message")]))
        notice = await asyncio.wait_for(queue.get(), 2)
        assert notice["type"] == "message"
    finally:
        hub.unsubscribe(key)
    token = bind_outbound(OutboundBinding(1, (1,), ("fixture",)))
    try:
        sent = hm.add_message(ev, "assistant", "answer")
    finally:
        reset_outbound(token)
    assert current_outbound() is None
    hm.attach_msg_id(sent, "m2")
    reply = hm.add_message(ev, "user", "next message", metadata={
        "msg_id": "m3", "reply_id": "m2", "at_list": ["other", "other", "real"],
    })
    assert hm.get_history_count(ev) == hm.head_seq(ev) == 3
    assert hm.find_by_seq(ev, 1) is rec and hm.find_by_msg_id(ev, "m2") is sent
    assert hm.get_tail(ev, 1) == [reply] and hm.records_after(ev, 1) == [sent, reply]
    # Both ends may have several records in a single system clock tick.
    sent.timestamp = reply.timestamp
    rec.timestamp = reply.timestamp - 1
    assert hm.get_before(ev, reply.timestamp + 1, 1) == [sent, reply]
    assert hm.get_before(ev, reply.timestamp, 1) == [rec]
    assert reply.link.reply_to_seq == 2 and sent.link.in_reply_to_seqs == (1,)
    assert hm.mark_command_hit(ev, "m3") and hm.is_command_hit("m3")
    for r in hm.get_history(ev):
        assert MessageRecord.from_dict(r.to_dict()) == r
    matches = hm.search_recent_for_cognition(group_id=None, user_id=ev.user_id, query="message")
    assert matches
    if not native:
        from plugin_bindings import binding_scope
        from port_errors import Unsupported

        if phase == "write":
            with connections(native, frames, "channel", "broadcast", "wrong", "recent"):
                try:
                    await row.send("forbidden")
                except Unsupported:
                    pass
                else:
                    raise AssertionError("unauthorized receiver")
            stored, = await manager.get_subscribe("history-target")
            assert row.WS_BOT_ID == stored.WS_BOT_ID == "expired" and not frames

        async def detached():
            return hm.get_history(ev)

        try:
            await asyncio.create_task(detached())
        except Unsupported:
            pass
        else:
            raise AssertionError("history escaped owner task")
        for actor, adapter, permission in (("other", "adapter", False), ("history-user", "other", False),
                                           ("history-user", "adapter", True)):
            with binding_scope(actor, adapter, True, writable=phase == "write", preferences=permission):
                assert not hm.get_history(ev)
    with connections(*target, "unused", "recent"):
        assert await row.send("announcement") == 0
    stored, = await manager.get_subscribe("history-target")
    assert row.WS_BOT_ID == stored.WS_BOT_ID == "recent"
    assert frames[0][0] == "recent" and frames[0][4]["receiver"] == "real"
    row.user_type, row.bot_self_id = "sub_channel", "real"
    with connections(native, frames, "sub_channel", "broadcast", "real", "recent"):
        assert await row.send("notice", extra_metadata={"source_label": "custom"}) == 0
    links = [r.link.to_dict() for r in hm.get_history(ev)]
    assert hm.clear_history(ev) and not hm.get_history(ev)
    assert hm.delete_session(ev) and not hm.list_sessions()
    from gsuid_core.handler import _record_inbound_history

    ev.sender = {"nickname": "fixture"}
    ev.raw_text, ev.content = " hello ", [Message("text", " hello ")]
    inbound = _record_inbound_history(ev)
    assert inbound.content == "hello" and inbound.user_name == "fixture"
    assert hm.get_history(ev) == [inbound]
    return dict(frames=frames, links=links, matches=[(r.content, score) for r, score in matches],
                preview=notice["message"]["preview"], persisted=stored.WS_BOT_ID, inbound=inbound.metadata)


async def check_delivery_history(orm):
    from gsuid_core.message_history import get_history_manager
    from gsuid_core.models import Event, Message
    from plugin_bindings import binding_scope
    from port_errors import Unsupported
    from sayu_compat import dispatch_event, NoMatch

    hm = get_history_manager()
    ev = Event(**vars(event("direct", "")), raw_text="fixture", content=[Message("text", "fixture")])
    for private in (False, True):
        with binding_scope("actor", "adapter", True, writable=True, account_records=private):
            try:
                await dispatch_event(ev, mapped=False)
            except NoMatch:
                pass
            else:
                raise AssertionError("unexpected handler")
            with orm.history.delivery(ev):
                assert hm.get_history_count(ev) == int(not private)
    with binding_scope("actor", "adapter", True, writable=True):
        with orm.history.delivery(ev):
            assert [r.content for r in hm.get_history(ev)] == ["fixture"]
        ev.bot_self_id = "other"
        with orm.history.delivery(ev):
            assert not hm.list_sessions()
        orm.retired = True
        orm.history.retire()
        try:
            hm.list_sessions()
        except Unsupported:
            return
        raise AssertionError("retired history accessible")


async def child(args):
    sys.addaudithook(offline)
    here = Path.cwd()
    if args.mode == "native":
        sys.path.insert(0, str(here))
        from gsuid_core.utils.database import base_models

        await base_models.init_database()
        from gsuid_core.utils.database import startup

        await startup.create_core_tables()
        from gsuid_core.subscribe import gs_subscribe

        try:
            results = await cases(gs_subscribe, args.phase)
            results["preferences"] = await preferences(gs_subscribe, args.phase, native=True)
            results["command"] = await command_changes(gs_subscribe, native=True)
            results["deliveries"] = await deliveries(gs_subscribe, native=True)
            results["broadcast"] = await broadcast_cases(True)
            results["history"] = await history_cases(gs_subscribe, args.phase, native=True)
            return {"observations": results}
        finally:
            await base_models.engine.dispose()
    sys.path.insert(0, str(args.archive))
    from plugin_bindings import binding_scope
    from plugin_orm import install_orm
    from plugin_subscribe import install_subscribe, target_scope, SubscriptionRoute
    from port_errors import Unsupported
    from sayu_compat import install, package
    from service_settings import management_scope
    from target_transport import UnsupportedMessage

    install("StarRailUID", "sr", here / "private", source_root=here)
    from plugin_bindings import install as install_bindings

    install_bindings(package, here / "private")
    orm = install_orm(package, here / "private", "StarRailUID")
    manager = install_subscribe(package, orm)
    with management_scope(writable=True):
        async with orm.startup():
            await orm.migrate()

    from gsuid_core.utils.database.models import Subscribe

    rejected = 0

    async def denied(awaitable):
        nonlocal rejected
        try:
            await awaitable
        except (Unsupported, UnsupportedMessage):
            rejected += 1
            return
        raise AssertionError("unexpected access")

    with binding_scope("actor", "adapter", True, writable=args.phase == "write"):
        results = await cases(manager, args.phase)
        changing = event("direct")
        changing.uid = "id"

        async def change_owner(value):
            await asyncio.sleep(0)
            changing.user_id = "other"
            return value

        await denied(manager.muti_task([changing], change_owner))

        async def cancel_batch():
            async def interrupted(value):
                asyncio.current_task().cancel()
                try:
                    await asyncio.sleep(0)
                except asyncio.CancelledError:
                    return "stale"

            with binding_scope("actor", "adapter", True):
                await manager.muti_task([event("direct")], interrupted, attr="user_id")

        cancelled, = await asyncio.gather(cancel_batch(), return_exceptions=True)
        assert isinstance(cancelled, asyncio.CancelledError)
        rows = await manager.get_subscribe("test")
        await denied(rows[0].send("unbound"))
        await denied(manager.get_subscribe("test", "somebody", "adapter", "direct"))
        if args.phase != "write":
            await denied(manager.add_subscribe("single", "denied", event("direct")))
        frames = []

        async def emit(frame, metadata):
            frames.append(frame)

        with target_scope(SubscriptionRoute("ws", "ws", "self", "group", "room", emit)):
            assert await rows[0].send("fixture") == 0
            await denied(rows[0].send("wrong target", force_direct=True))
            await denied(asyncio.create_task(rows[0].send("detached")))
            await denied(rows[0].send(None))
            with binding_scope("actor", "adapter", True):
                await denied(rows[0].send("other invocation"))
        await denied(rows[0].send("expired"))
        assert frames == [[{"type": "text", "data": "fixture"}]]

        async def fail(parts, metadata):
            raise OSError("transport refused")

        with target_scope(SubscriptionRoute("ws", "ws", "self", "group", "room", fail)):
            try:
                await rows[0].send("undelivered")
            except OSError as exc:
                assert str(exc) == "transport refused"
            else:
                raise AssertionError("a failed send returned success")
        results["deliveries"] = await deliveries(manager, native=False)
        results["broadcast"] = await broadcast_cases(False, denied)
    results["preferences"] = await preferences(manager, args.phase, native=False)
    results["command"] = await command_changes(manager, native=False)
    with binding_scope("history-user", "adapter", True, writable=args.phase == "write"):
        results["history"] = await history_cases(manager, args.phase, native=False)
    direct = event("direct", "")
    direct.WS_BOT_ID = ""
    with binding_scope("actor", "adapter", True, preferences=True, account_records=True,
                       subscription_event=("self", "m")):
        await denied(Subscribe.ensure_owner(direct))
        await denied(Subscribe._ensure_owner_row(direct))
        await denied(manager.add_subscribe("single", "主人用户", direct))
        for key, value in (
            ("bot_id", "foreign"), ("user_id", "foreign"), ("bot_self_id", "other"),
            ("msg_id", "stale"), ("WS_BOT_ID", "another"), ("group_id", "room"),
            ("user_type", "group"),
        ):
            other = SimpleNamespace(**{**vars(direct), key: value})
            await denied(manager.delete_subscribe("single", "local", other))
        await denied(asyncio.create_task(manager.delete_subscribe("single", "local", direct)))
        await denied(Subscribe.update_data_by_data({"uid": "a"}, {"bot_id": "another"}))
        await denied(manager.delete_subscribe("single", "local", direct, WS_BOT_ID="other"))
        (row,) = await manager.get_subscribe("local")
        assert row.extra_message == "10" and row.extra_data == "kept"
    for scope in (nullcontext(), binding_scope("actor", "adapter", False)):
        with scope:
            await denied(manager.get_subscribe("test"))
    with binding_scope("other", "adapter", True):
        assert not await manager.get_subscribe("test")
        assert not await manager.get_subscribe("local")
        assert not await manager.get_subscribe("主人用户")
    assert rejected == (28 if args.phase == "write" else 29)
    await check_delivery_history(orm)
    return {"observations": results, "denied": rejected}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("loader", "native"))
    parser.add_argument("--phase", choices=("write", "reopen"))
    parser.add_argument(
        "--reference", type=Path, default=REFERENCE
    )
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--worker-sha256")
    parser.add_argument("--loader-python", type=Path)
    parser.add_argument("--profile", choices=("starrail", "genshin", "waves"), default="starrail")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.mode:
        result = asyncio.run(child(args))
    else:
        profile = json.loads((ROOT / "profiles/lock.json").read_bytes())[args.profile]
        exe = args.loader_python.resolve() if args.loader_python else selected(
            ROOT / ".sayu-local" / args.profile,
            (ROOT / f"profiles/{args.profile}-requirements.txt").read_bytes(),
        )[0]
        with tempfile.TemporaryDirectory(prefix="sayu-subscribe-") as folder:
            root = Path(folder)
            archive = args.archive.resolve() if args.archive else root / "worker.pyz"
            if not args.archive:
                archive.write_bytes(worker_archive(profile))
            result = {"reference": REFERENCE_COMMIT, "worker_sha256": sha256(archive.read_bytes()).hexdigest(),
                      "denied": []}
            if args.archive and result["worker_sha256"] != args.worker_sha256:
                raise ValueError("expected worker digest is required")
            for kind, python in (("native", sys.executable), ("loader", exe)):
                work = root / kind
                work.mkdir()
                if kind == "native":
                    result.update(copy_reference(args.reference.resolve(), work))
                    if result["verified_blobs"] != MANIFEST_BLOBS:
                        raise ValueError("incomplete native reference")
                phases = []
                for phase in ("write", "reopen"):
                    out = work / (phase + ".json")
                    subprocess.run(
                        [
                            str(python),
                            "-IB",
                            "-X",
                            "utf8",
                            __file__,
                            "--mode",
                            kind,
                            "--phase",
                            phase,
                            "--archive",
                            str(archive),
                            "--output",
                            str(out),
                        ],
                        cwd=work,
                        check=True,
                        timeout=120,
                    )
                    data = json.loads(out.read_bytes())
                    phases.append(data["observations"])
                    if kind == "loader":
                        result["denied"].append(data["denied"])
                result[kind] = phases
            if (
                result["loader"] != result["native"]
                or result["loader"][0] != result["loader"][1]
            ):
                raise AssertionError("subscription observations or recovery differ")
    args.output.write_text(
        json.dumps(result, ensure_ascii=True) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
