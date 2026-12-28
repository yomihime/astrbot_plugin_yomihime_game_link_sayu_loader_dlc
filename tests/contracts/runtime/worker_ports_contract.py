"""Compare the explicit worker channel, message frames, catalog and media RPC."""

import asyncio
from hashlib import sha256
import json
from pathlib import Path
import sys

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


def probes(script="tests/contracts/runtime/worker_ports_contract.py"):
    return (
        ("runtime_bridge.worker_proxies", script,
         "ActiveBotProxyMap ActiveBotProxyMap.sync_ids WorkerBotProxy WorkerBotProxy.send WorkerBotProxy.reply "
         "WorkerBotProxy.send_option WorkerBotProxy.target_send WorkerBotProxy.receive_resp WorkerGsLoggerProxy "
         "WorkerGsLoggerProxy.info WorkerRmProxy WorkerRmProxy.register WorkerRmProxy.aregister WorkerRmProxy.peek "
         "WorkerRmProxy.flush_pending WorkerRmProxy.apeek WorkerRmProxy.get WorkerRmProxy.ahas WorkerRmProxy.has "
         "WorkerRmProxy.unregister WorkerRmProxy.register_audio WorkerRmProxy.register_video "
         "WorkerRmProxy.aregister_file set_active_worker_runtime"),
        ("runtime_bridge.worker_shim", script,
         "WorkerRuntimeState WorkerRuntimeState.snapshot_baselines WorkerRuntimeState.build_full_catalog "
         "WorkerRuntimeState.register_ai_tool WorkerRuntimeState.handle_session_wait_deliver "
         "WorkerRuntimeState.handle_session_wait_cancel WorkerRuntimeState.attach_loop WorkerRuntimeState.flush_logs "
         "WorkerRuntimeState.filter_plugin_hooks WorkerRuntimeState.enqueue_log WorkerShimMetaFinder "
         "WorkerShimMetaFinder.find_spec"),
        ("runtime_bridge.spool", script,
         "get_ipc_spool_dir write_spool_blob_sync write_spool_blob read_and_unlink_spool_blob "
         "read_and_unlink_spool_blob_sync unlink_spool_blob_sync cleanup_worker_spool_sync"),
        ("runtime_bridge.rm_rpc_host", script, "handle_rm_async_rpc handle_rm_batch_flush_rpc"),
    )


class Channel:
    """The external adapter is local. Both endpoints use the actual RM RPC."""

    closed = False
    cancel = False

    def __init__(self):
        self.requests = []
        self.pushes = []
        self.media = []
        self.logs = []

    async def request(self, frame, **kwargs):
        import msgspec
        from gscore_sdk.wire import rpc_frames as wire
        from gscore_sdk.wire.codec import event_to_wire
        from gscore_sdk.wire.messages import Event
        from gsuid_core.runtime_bridge.rm_rpc_host import handle_rm_async_rpc, handle_rm_batch_flush_rpc

        if isinstance(frame, wire.RmBatchFlushReq):
            self.media.append([[item.kind, bool(item.blob)] for item in frame.items])
            return await handle_rm_batch_flush_rpc(frame, authenticated_plugin="fixture")
        if isinstance(frame, wire.RmAsyncReq):
            response = await handle_rm_async_rpc("fixture", frame)
            self.media.append([frame.op, response.ok, response.found, bool(response.blob)])
            return response
        if isinstance(frame, wire.SessionWaitRegister):
            self.requests.append([frame.invoke_id, frame.session_id, frame.mode])
            if self.cancel:
                self.state.handle_session_wait_cancel(wire.SessionWaitCancel(
                    invoke_id=frame.invoke_id, session_id=frame.session_id,
                ))
            else:
                self.state.handle_session_wait_deliver(wire.SessionWaitDeliver(
                    invoke_id=frame.invoke_id, session_id=frame.session_id,
                    event=event_to_wire(Event(user_id="reader", text="answer")),
                ))
            return wire.SessionWaitRegisterResp()
        if isinstance(frame, (wire.BotSendReq, wire.TargetSendReq)):
            assert not frame.blobs
            values = msgspec.to_builtins(frame)
            if "extra_json" in values:
                values["extra_json"] = json.loads(values["extra_json"])
            # Platform-independent message metadata and the actual wire body.
            values.pop("event", None)
            self.requests.append(values)
            if isinstance(frame, wire.TargetSendReq):
                return wire.TargetSendResp(recall_ids=["target"])
            return wire.BotSendResp(recall_ids=[frame.action])
        raise AssertionError(type(frame))

    async def push(self, frame, **kwargs):
        from gscore_sdk.wire import rpc_frames as wire

        if isinstance(frame, wire.LogBatchPush):
            self.logs.extend((r.plugin_name, r.level, r.message, r.trace_id) for r in frame.records)
        elif isinstance(frame, wire.CatalogDeltaUpdate):
            self.pushes.append([frame.plugin_name, [tool.name for tool in frame.tools]])
        elif isinstance(frame, wire.SessionWaitCancel):
            self.pushes.append([frame.invoke_id, frame.session_id, frame.reason])
        else:
            raise AssertionError(type(frame))


def build_state():
    from gsuid_core.runtime_bridge import spool, worker_shim as shim

    channel = Channel()
    state = shim.WorkerRuntimeState(
        plugin_name="fixture", channel=channel, worker_secret="", spool_dir=spool.get_ipc_spool_dir(),
    )
    channel.state = state
    state.attach_loop(asyncio.get_running_loop())
    return state


async def catalog(state):
    from types import ModuleType
    from gsuid_core.runtime_bridge import worker_shim as shim
    from gsuid_core.server import core_start_def, on_core_start

    sentinel = ModuleType("fixture.local")
    finder = shim.WorkerShimMetaFinder({"fixture.local": sentinel})
    spec = finder.find_spec("fixture.local", None)
    assert spec.loader.create_module(spec) is sentinel
    assert finder.find_spec("fixture.ordinary", None) is None

    state.snapshot_baselines()

    @on_core_start
    async def start():
        return "ready"

    async def lookup(value: str, count: int = 1) -> str:
        """Look up a label."""
        return value * count

    state.entities_raw.append({"title": "clock", "content": "hand"})
    state.image_entities_raw.append({"path": "tile.png"})
    state.ready_sent = True
    state.register_ai_tool(lookup, category="search", aliases=["find"], check_kwargs={"a": 1})
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert state.channel.pushes == [["fixture", ["lookup"]]]
    assert await state.tool_handlers["lookup"]("xy", 2) == "xyxy"
    hooks = state.filter_plugin_hooks(core_start_def, state.baseline_start_hooks)
    assert len(hooks) == 1 and await hooks[0].func() == "ready"
    full = state.build_full_catalog()
    tool, = full.tools
    assert tool.name == "lookup" and tool.plugin == "fixture"
    return dict(plugin=full.plugin_name, entities=[e.id for e in full.entities],
                images=[e.id for e in full.image_entities], tool=tool.name, aliases=tool.aliases,
                category=tool.category, schema=json.loads(tool.json_schema_json))


async def messages(state):
    from gscore_sdk.wire.codec import event_to_wire
    from gscore_sdk.wire.messages import Event
    from gscore_sdk.wire.rpc_frames import ToolContextDTO
    from gsuid_core.runtime_bridge import worker_proxies as worker

    ev = Event(user_id="reader", bot_id="adapter", group_id="room", user_type="group", text="input")
    current = worker.set_worker_invoke_ctx("call", "trace")
    worker.set_active_worker_runtime(state)
    try:
        state.active_bot_map.sync_ids(["adapter", "other"])
        state.active_bot_map.sync_ids(["adapter"])
        assert list(state.active_bot_map) == ["adapter"]
        bot = worker.WorkerBotProxy(None, ev)
        assert bot.session_id == "adapter%%%room%%%reader"
        assert await bot.send("start", at_sender=True, extra_metadata={"page": 2}) == ["send"]
        assert await bot.reply("answer", wait_recall=True) == ["reply"]
        assert await bot.send_option("choose", ["one", "two"]) == ["send_option"]
        assert await bot.target_send("next", "direct", "recipient") == ["target"]
        tool = worker.build_worker_run_context(state, ToolContextDTO(
            ev=event_to_wire(ev), has_bot=True, allow_user_outbound=True,
        ), invoke_id="tool")
        assert await tool.deps.bot.send("lookup") == ["send"]
        assert not state.channel.requests[-1]["is_command"]
        await bot.logger.info("received")
        await state.flush_logs()
        assert state.channel.logs == [("fixture", "INFO", "received", "trace")]
        assert (await bot.receive_resp(timeout=2)).text == bot.ev.text == "answer"
        state.channel.cancel = True
        assert await bot.receive_resp(timeout=2) is None
    finally:
        worker.set_active_worker_runtime(None)
        worker.reset_worker_invoke_ctx(current)
    return bot


async def media(state):
    from gscore_sdk.wire import rpc_frames as wire
    from gsuid_core.runtime_bridge import spool
    from gsuid_core.utils.resource_manager import RM, ResourceNotFoundError

    from gscore_sdk.runtime.protocol import RmBackendProtocol, RuntimeBackend

    proxy = state.rm_proxy
    large = b"p" * (spool.SPOOL_THRESHOLD_BYTES + 1)
    backend = state.sdk_backend
    assert isinstance(backend, RuntimeBackend) and isinstance(backend.rm, RmBackendProtocol)
    assert backend.mode == "isolated"
    from gscore_sdk.wire.messages import Event

    assert await backend.send("sdk-call", Event(user_id="reader"), "sdk text") == ["send"]
    resource = await backend.rm.aregister(large)
    assert await backend.rm.get(resource) == large
    small = b"inline"
    rid = proxy.register(small)
    aid = proxy.register_audio(large)
    vid = proxy.register_video(b"sample")
    assert proxy.peek(rid) == small and proxy.has(vid) and rid not in RM._store
    assert await proxy.get(rid) == small
    assert await proxy.apeek(aid) == large and await proxy.ahas(vid)
    assert await proxy.get(aid) == large
    file_id = await proxy.aregister_file("sample.txt|cHJvYmU=")
    assert file_id and await proxy.apeek(file_id) == "sample.txt|cHJvYmU="
    assert await proxy.aregister_file("empty|") is None
    key = await proxy.aregister(large)
    assert (await proxy.get(key)) == large
    another = proxy.register(large)
    proxy.unregister(another)
    assert not await proxy.ahas(another)
    assert not list(state.spool_dir.rglob("*.bin"))

    # Invalid batches are atomic and consume any remaining spooled data.
    ref = await spool.write_spool_blob("fixture", 7, large)
    first = "img_" + "1" * 16
    invalid = await state.channel.request(wire.RmBatchFlushReq(items=[
        wire.RmFlushItem(resource_id=first, kind="image", inline_bytes=small),
        wire.RmFlushItem(resource_id="bad", kind="image", blob=ref),
    ]))
    assert not invalid.ok and first not in RM._store and not Path(ref.spool_path).exists()
    try:
        await proxy.get(first)
    except ResourceNotFoundError:
        pass
    else:
        raise AssertionError("missing resource resolved")
    ref = spool.write_spool_blob_sync("fixture", 8, small)
    assert spool.read_and_unlink_spool_blob_sync(ref, plugin_name="fixture") == small
    assert not Path(ref.spool_path).exists()
    spool.write_spool_blob_sync("fixture", 9, large)
    assert spool.cleanup_worker_spool_sync("fixture") == 1
    return dict(digest=sha256(large).hexdigest(), rejected=invalid.error, requests=state.channel.media)


async def denied(*operations):
    import inspect
    from port_errors import Unsupported

    for operation in operations:
        try:
            reply = operation()
            if inspect.isawaitable(reply):
                await reply
        except Unsupported:
            continue
        raise AssertionError("channel operation escaped its owner")


async def isolation(state):
    from gscore_sdk.wire import rpc_frames as wire
    from gsuid_core.runtime_bridge import spool
    from gsuid_core.utils.resource_manager import RM
    from plugin_bindings import binding_scope, _current

    with binding_scope("first", "adapter", True, writable=True):
        own = build_state()
        resource = await own.rm_proxy.aregister(b"first")
        ref = await spool.write_spool_blob("fixture", 10, b"owner")
        assert await own.rm_proxy.get(resource) == b"first"
        saved_get = own.sdk_backend.rm.get
        saved_pack = own.sdk_backend.pack_any_payload_sync
        contexts = []
        push = own.channel.push

        async def observed(*args, **kwargs):
            contexts.append(_current.get())
            return await push(*args, **kwargs)

        own.channel.push = observed
        for n in range(32):
            own.enqueue_log("INFO", f"log {n}")
    with binding_scope("second", "adapter", True, writable=True):
        await denied(
            lambda: own.rm_proxy.peek(resource), lambda: saved_get(resource), lambda: saved_pack(b"foreign"),
            lambda: own.sdk_backend.rm, own.flush_logs,
            lambda: spool.read_and_unlink_spool_blob_sync(ref),
            lambda: spool.write_spool_blob_sync("foreign", 12, b"x"),
        )
        assert not contexts
        async with asyncio.timeout(2):
            while not contexts:
                await asyncio.sleep(0)
        assert contexts == [None] and len(own.channel.logs) == 32
        other = build_state()
        fresh = "img_" + "2" * 16
        result = await other.channel.request(wire.RmBatchFlushReq(items=[
            wire.RmFlushItem(resource_id=key, kind="image", inline_bytes=b"second")
            for key in (fresh, resource)
        ]))
        assert not result.ok and fresh not in RM._store and resource not in RM._store
        assert not (await other.rm_proxy.ahas(resource))
    with binding_scope("first", "adapter", True, writable=True):
        assert await own.rm_proxy.get(resource) == b"first"
        assert await spool.read_and_unlink_spool_blob(ref) == b"owner"
        assert await saved_get(resource) == b"first"
    assert state.spool_dir.is_dir()


async def exercise(side, worker):
    sys.addaudithook(offline)
    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
    else:
        sys.path.insert(0, str(worker))
        from plugin_runtime import PluginRuntime
        from sayu_compat import install

        data = Path.cwd() / "data"
        install("fixture", "", data)
        runtime = PluginRuntime(data)
        runtime.install(Path.cwd(), "fixture")
    try:
        state = build_state()
        tools = await catalog(state)
        bot = await messages(state)
        rpc = await media(state)
        if side != "native":
            await isolation(state)
            pack = state.sdk_backend.pack_any_payload_sync
            register = state.sdk_backend.rm.aregister
        result = dict(catalog=tools, media=rpc, messages=state.channel.requests,
                      pushes=state.channel.pushes, logs=state.channel.logs)
    finally:
        if side != "native":
            await runtime.stop()
    if side != "native":
        assert not state.spool_dir.exists()
        payload = b"z" * (2 * 1024 * 1024)
        await denied(lambda: bot.send("late"), state.flush_logs, lambda: pack(payload), lambda: register(payload))
        assert not state.spool_dir.exists()
    return result


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
