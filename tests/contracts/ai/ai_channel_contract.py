"""Exercise the pinned catalog, RPC frames and private reverse calls without a model."""

from contextlib import AsyncExitStack
import json
from pathlib import Path
import sys
from unittest import TestCase

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


PLUGIN = "LocalTools"


def probes(script="tests/contracts/ai/ai_channel_contract.py"):
    return (
        ("runtime_bridge.ai_bridge", script,
         "mount_remote_ai_catalog unmount_remote_ai_catalog replay_pending_ai_catalogs "
         "handle_host_ai_service_rpc handle_sync_knowledge_rpc"),
        ("runtime_bridge.supervisor_catalog", script,
         "as_target_type decode_button_options decode_outbound_segments decode_one_segment"),
    )


async def segments():
    from gsuid_core.runtime_bridge import spool, supervisor_catalog as catalog

    ref = await spool.write_spool_blob(PLUGIN, 1, b"first")
    extra = await spool.write_spool_blob(PLUGIN, 2, b"unused")
    body = [{"type": "node", "data": [
        {"type": "record", "blob_key": "one"}, {"type": "image", "blob_key": "one"},
        {"type": "text", "data": "label"},
    ]}]
    msg, = await catalog.decode_outbound_segments(PLUGIN, json.dumps(body), {"one": ref, "extra": extra})
    assert not Path(ref.spool_path).exists() and not Path(extra.spool_path).exists()
    assert msg.data[1].data == b""
    return (msg.type, msg.data[0].data, msg.data[2].data, catalog.as_target_type("direct"),
            catalog.as_target_type("bad"), catalog.decode_button_options([["a", "b"], ["c"]]))


def sample():
    from gscore_sdk.wire import catalog as c

    tool = c.ToolSpec(
        name="select_title", plugin=PLUGIN, description="Return a title", has_check_func=True,
        params=[c.ToolParamSpec(name="position")], track_health=False,
        json_schema_json=json.dumps({"type": "object", "properties": {"position": {"type": "integer"}},
                                     "required": ["position"]}),
    )
    trigger = c.TriggerSpec(
        trigger_id="search", sv_name="Atlas", plugin_name=PLUGIN, type="command", keyword="pick",
        command_key="tool:lookup_name", prefix="/", to_ai_doc="Select a title", to_ai_keywords=["pick", "pick all"],
    )
    service = c.SvSpec(name="Atlas", plugin_name=PLUGIN, triggers=[trigger])
    return c.PluginCatalog(plugin_name=PLUGIN, tools=[tool], svs=[service])


class Endpoint:
    def __init__(self):
        self.accept = False
        self.calls = []

    async def __call__(self, req, **kwargs):
        from gscore_sdk.wire import rpc_frames as wire
        from gscore_sdk.wire.codec import wire_to_event
        from gsuid_core.runtime_bridge import spool

        if isinstance(req, wire.CheckToolPermReq):
            self.calls.append(["check", req.tool_name, self.accept, kwargs["timeout"]])
            return wire.CheckToolPermResp(passed=self.accept, message="" if self.accept else "not permitted")
        if isinstance(req, wire.InvokeTriggerReq):
            event = wire_to_event(req.event)
            self.calls.append(["trigger", req.trigger_id, event.user_id, event.command, event.text,
                               event.raw_text, req.mode, req.is_command])
            return wire.InvokeTriggerDone(invoke_id=req.invoke_id, ai_texts=[event.text.upper()])
        if isinstance(req, wire.InvokeToolReq):
            args = json.loads(req.kwargs_json)
            self.calls.append(["tool", req.tool_name, args, kwargs["timeout"], kwargs["allow_user_outbound"]])
            if args["position"] == 0:
                return wire.InvokeToolDone(invoke_id=req.invoke_id, ok=False, error="empty")
            if args["position"] == 3:
                blob = await spool.write_spool_blob(PLUGIN, 3, b"page")
                return wire.InvokeToolDone(invoke_id=req.invoke_id, result_kind="message",
                                           result_message_json='{"type":"image","blob_key":"data"}',
                                           result_message_blobs={"data": blob})
            return wire.InvokeToolDone(invoke_id=req.invoke_id, result_text="title",
                                       extra_patch_json='{"direct_user_sent":true,"ignored":false}')
        raise AssertionError(type(req))


async def catalog(loader):
    from pydantic_ai import RunContext
    from pydantic_ai.usage import RunUsage
    from gsuid_core.ai_core import register
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.models import Event
    from gsuid_core.runtime_bridge import ai_bridge as bridge, spool
    from gsuid_core.sv import SV
    from gscore_sdk.wire.rpc_frames import HostAiServiceReq, SyncKnowledgeReq

    actual = sample()
    endpoint = Endpoint()
    assert ai_config.set_config("enable", False)
    bridge.mount_remote_ai_catalog(actual, rpc_call=endpoint)
    store = bridge.pending_ai_catalog_store
    assert store.list_plugins() == [PLUGIN]
    assert bridge.replay_pending_ai_catalogs(lambda _: endpoint) == 0
    ref = await spool.write_spool_blob(PLUGIN, 4, b"unused")
    closed = await bridge.handle_host_ai_service_rpc(
        HostAiServiceReq(service="query_knowledge", blobs={"unused": ref}), plugin_name=PLUGIN,
    )
    sync = await bridge.handle_sync_knowledge_rpc(SyncKnowledgeReq(plugin_name=PLUGIN), authenticated_plugin=PLUGIN)
    assert not closed.ok and not sync.ok and not Path(ref.spool_path).exists()
    assert ai_config.set_config("enable", True)
    SV("Atlas", pm=6)
    assert bridge.replay_pending_ai_catalogs(lambda _: None) == 0 and store.list_plugins() == [PLUGIN]
    assert bridge.replay_pending_ai_catalogs(lambda _: endpoint) == 1 and not store.list_plugins()
    tool = register.find_tool_base("select_title")
    trigger = register.find_tool_base("lookup_name")
    assert tool.plugin == trigger.plugin == PLUGIN
    event = Event(user_id="reader", user_type="direct", user_pm=6, bot_id="local", text="original")
    ctx = RunContext(deps=ToolContext(ev=event, allow_user_outbound=False), model=None, usage=RunUsage())
    denied = await tool.tool.function(ctx, 2)
    assert "not permitted" in denied and len(endpoint.calls) == 1
    endpoint.accept = True
    label = await tool.tool.function(ctx, position=1)
    assert "title" in label and ctx.deps.extra["direct_user_sent"] and "ignored" not in ctx.deps.extra
    failure = await tool.tool.function(ctx, 0)
    assert "empty" in failure
    image = await tool.tool.function(ctx, 3)
    assert "未发送" in image and not list(spool.get_ipc_spool_dir().rglob("*.bin"))
    answer = await trigger.tool.function(ctx, text="pick all bean")
    assert "BEAN" in answer and endpoint.calls[-1][3:5] == ["pick all", "bean"]
    bridge.unmount_remote_ai_catalog(PLUGIN)
    assert register.find_tool_base(tool.name) is None and register.find_tool_base(trigger.name) is None
    if loader:
        from port_errors import Unsupported
        with TestCase().assertRaises(Unsupported):
            await tool.tool.function(ctx, 5)
        actual.plugin_name = "other"
        with TestCase().assertRaises(Unsupported):
            bridge.mount_remote_ai_catalog(actual, rpc_call=endpoint)
        await loader_boundaries(ctx)
    return dict(disabled=[closed.error, sync.error], denied=denied, label=label, failure=failure,
                image=image, answer=answer, calls=endpoint.calls)


async def loader_boundaries(ctx):
    from gscore_sdk.wire import catalog as c, rpc_frames as wire
    from gsuid_core.ai_core import register
    from gsuid_core.runtime_bridge import ai_bridge as bridge, spool
    from port_errors import Unsupported
    from service_settings import management_scope

    pending = bridge.pending_ai_catalog_store
    foreign = sample()
    foreign.plugin_name = "other"
    with TestCase().assertRaises(Unsupported):
        pending.save_catalog(foreign)
    actual = sample()
    schema = '{"type":"object","properties":{}}'
    actual.tools.append(c.ToolSpec(name="manager", plugin=PLUGIN, description="Restricted", pm=0,
                                   json_schema_json=schema))
    pending.save_catalog(actual)
    with management_scope():
        for change in (lambda: pending.save_catalog(actual), lambda: pending.remove_plugin(PLUGIN), pending.pop_all):
            with TestCase().assertRaises(Unsupported):
                change()
        local = bridge.PendingAiCatalogStore()
        local.save_catalog(foreign)
        assert local.pop_all()[0].plugin_name == "other"
    assert pending.list_plugins() == [PLUGIN]
    endpoint = Endpoint()
    assert bridge.replay_pending_ai_catalogs(lambda _: endpoint) == 1
    try:
        with TestCase().assertRaises(Unsupported):
            await register.find_tool_base("manager").tool.function(ctx)
        trigger = register.find_tool_base("lookup_name")
        with TestCase().assertRaises(TypeError):
            await trigger.tool.function(ctx, text="pick all bean", _chk=None)
        assert not endpoint.calls
        tool = register.find_tool_base("select_title")
        denied = await tool.tool.function(ctx, 2, _check_fn=None, _spec=actual.tools[1])
        assert "not permitted" in denied and endpoint.calls == [["check", "select_title", False, 10.0]]
    finally:
        bridge.unmount_remote_ai_catalog(PLUGIN)

    async def late_response(req, **kwargs):
        blob = await spool.write_spool_blob(PLUGIN, 5, b"late")
        if revoke:
            bridge.unmount_remote_ai_catalog(PLUGIN)
        return wire.InvokeToolDone(
            invoke_id=req.invoke_id if revoke else "different", result_kind="blob", result_blob=blob,
            extra_patch_json='{"direct_user_sent":false}',
        )

    late = c.ToolSpec(name="late", plugin=PLUGIN, description="Late response", timeout=None, track_health=False,
                      json_schema_json=schema)
    bridge.mount_remote_ai_catalog(c.PluginCatalog(plugin_name=PLUGIN, tools=[late]), rpc_call=late_response)
    tool = register.find_tool_base("late")
    ctx.deps.extra["direct_user_sent"] = True
    for revoke in (False, True):
        with TestCase().assertRaises(Unsupported):
            await tool.tool.function(ctx)
        assert ctx.deps.extra["direct_user_sent"] and not list(spool.get_ipc_spool_dir().rglob("*.bin"))


async def artifacts():
    from gscore_sdk.wire.rpc_frames import HostAiServiceReq
    from gsuid_core.runtime_bridge.ai_bridge import handle_host_ai_service_rpc
    from gsuid_core.ai_core.planning.models import AIAgentArtifact

    async def put(**params):
        return await handle_host_ai_service_rpc(
            HostAiServiceReq(service="put_artifact", payload_json=json.dumps(params)), plugin_name=PLUGIN,
        )

    forbidden = await put(plan_task_id="elsewhere", payload="deny")
    assert not forbidden.ok and "Unverified" in forbidden.error
    reply = await put(payload="catalog report", summary="check")
    assert reply.ok, reply.error
    info = json.loads(reply.result_json)
    row = await AIAgentArtifact.get_by_id(info["id"])
    assert row and row.payload_inline == "catalog report"
    return [row.task_id, row.root_task_id, row.summary, row.payload_inline, info["size_bytes"], forbidden.error]


async def knowledge():
    from gsuid_core.ai_core.rag import base
    from gsuid_core.ai_core.rag.knowledge import sync_knowledge

    assert sync_knowledge.__module__ == "gsuid_core.ai_core.rag.knowledge"
    from gsuid_core.ai_core.rag.embedding.base import EmbeddingProvider
    from gsuid_core.ai_core.rag.embedding_registry import EmbeddingProviderEntry, register_embedding_provider
    from gsuid_core.ai_core.rag.qlocal import LocalQdrant
    from gsuid_core.runtime_bridge import ai_bridge as bridge
    from gscore_sdk.wire.catalog import EntitySpec
    from gscore_sdk.wire.rpc_frames import HostAiServiceReq, SyncKnowledgeReq

    class Count(EmbeddingProvider):
        @property
        def dimension(self):
            return 3

        @property
        def max_input_tokens(self):
            return 8192

        def embed_sync(self, texts):
            return [[float(text.count(c)) for c in "甲乙丙"] for text in texts]

    register_embedding_provider(EmbeddingProviderEntry("count", Count, plugin=PLUGIN))
    base.embedding_provider = Count()
    base.embedding_model = base._EmbeddingModelWrapper(base.embedding_provider)
    base.client = LocalQdrant(Path(":memory:"))
    try:
        entry = EntitySpec(id="title", title="甲", plugin="foreign", content="甲甲")
        sync = await bridge.handle_sync_knowledge_rpc(
            SyncKnowledgeReq(plugin_name="foreign", entities=[entry]), authenticated_plugin=PLUGIN,
        )
        assert sync.ok, sync.error
        query = await bridge.handle_host_ai_service_rpc(
            HostAiServiceReq(service="query_knowledge", payload_json='{"query":"甲","plugin_filter":["other"]}'),
            plugin_name=PLUGIN,
        )
        assert query.ok, query.error
        points = json.loads(query.result_json)
        assert points and points[0]["payload"]["plugin"] == PLUGIN
        return [points[0]["payload"][key] for key in ("title", "content", "plugin")]
    finally:
        await base.client.close()
        base.client = None
        base.embedding_provider = base.embedding_model = None


async def exercise(side, worker):
    sys.addaudithook(offline)
    loader = side == "loader"
    sys.path.insert(0, str(worker if loader else Path.cwd()))
    async with AsyncExitStack() as stack:
        if loader:
            from plugin_runtime import PluginRuntime
            from sayu_compat import install
            from service_settings import management_scope
            from plugin_bindings import binding_scope

            data = Path.cwd() / "data"
            install(PLUGIN, "", data, source_root=Path.cwd(), runtime_mode="package")
            runtime = PluginRuntime(data)
            runtime.install(Path.cwd(), PLUGIN)
            stack.push_async_callback(runtime.stop)
            stack.enter_context(management_scope(writable=True))
            async with runtime.orm.startup():
                await runtime.orm.migrate()
        else:
            from gsuid_core.ai_core.configs.ai_config import ai_config
            from contracts.ai.ai_planning_contract import native_database

            # Initialize the real provider interfaces before testing a gate
            # change. Starting the reference with AI off installs its shell.
            assert ai_config.set_config("enable", True)
            await stack.enter_async_context(native_database())
        report = dict(segments=await segments(), catalog=await catalog(loader))
        if loader:
            stack.enter_context(binding_scope("reader", "local", True, writable=True))
        report.update(artifacts=await artifacts(), knowledge=await knowledge())
        return report


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
