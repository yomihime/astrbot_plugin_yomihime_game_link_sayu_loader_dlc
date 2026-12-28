"""Compare local AI catalog buffering, argument validation and tool wire data."""

from inspect import signature
import json
from pathlib import Path
import sys
from types import SimpleNamespace

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


def probes(script="tests/contracts/ai/ai_bridge_contract.py"):
    return (("runtime_bridge.ai_bridge", script, (
        "ALLOWED_EXTRA_PATCH_KEYS PendingAiCatalogStore RemoteRpcCaller build_validator_from_json_schema "
        "map_positional_args_to_kwargs merge_extra_patch pending_ai_catalog_store serialize_tool_context "
        "RemoteRpcCaller.__call__ PendingAiCatalogStore.__init__ PendingAiCatalogStore.save_catalog "
        "PendingAiCatalogStore.remove_plugin PendingAiCatalogStore.pop_all PendingAiCatalogStore.list_plugins"
    )), ("runtime_bridge.worker_proxies", script, (
        "WorkerPlanContext WorkerRunContext WorkerToolContext WorkerScoredPoint WorkerArtifactRef "
        "WorkerArtifactRef.__getitem__ WorkerScoredPoint.__getitem__ bind_worker_plan_ctx get_worker_plan_ctx "
        "reset_worker_plan_ctx get_current_trace_id set_worker_invoke_ctx reset_worker_invoke_ctx "
        "build_worker_run_context bind_ai_mock_ctx reset_ai_mock_ctx current_ai_mock_ctx"
    )), ("runtime_bridge.worker_shim", script, (
        "set_suppress_catalog_capture reset_suppress_catalog_capture is_catalog_capture_suppressed"
    )))


def validation(bridge):
    from pydantic_core import ValidationError

    schema = {"required": ["ids"], "properties": {
        "ids": {"type": "array", "items": {"type": "integer"}},
        "flag": {"type": "boolean", "default": False},
        "value": {"type": ["integer", "string", "null"]},
        "mode": {"enum": ["one", "two", None]},
        "meta": {"type": "object", "nullable": True},
        "name": {"type": ["string", "null"], "default": None},
        "size": {"anyOf": [{"type": "number"}, {"type": "null"}]},
        "choice": {"anyOf": [{"type": "integer"}, {"type": "boolean"}]},
    }}
    validator = bridge.build_validator_from_json_schema("sample", schema)
    open_validator = bridge.build_validator_from_json_schema("sample", schema, allow_extra=True)
    args = dict(ids=["1", 2], value=None, mode="one", meta={"nested": 2}, size="2.5", choice=True, other=3)
    closed = validator.validate_python(args)
    assert closed["ids"] == [1, 2] and closed["flag"] is False and "other" not in closed
    assert open_validator.validate_python(args) == dict(closed, other=3)
    second = validator.validate_json('{"ids":[],"value":"text","mode":null,"meta":null,"size":null}')
    try:
        validator.validate_python({"mode": "three", "size": "bad"})
    except ValidationError as exc:
        errors = [(e["loc"], e["type"]) for e in exc.errors()]
        assert len(errors) == 3
    else:
        raise AssertionError("invalid tool arguments accepted")
    return closed, second, errors


def arguments(bridge):
    from gscore_sdk.wire.catalog import ToolSpec, ToolParamSpec

    params = [ToolParamSpec("a"), ToolParamSpec("b", kind="keyword_only"), ToolParamSpec("c")]
    tool = ToolSpec("sample", "fixture", "", params=params)
    flexible = ToolSpec("sample", "fixture", "", params=params + [ToolParamSpec("rest", kind="var_positional")])
    kwargs = {"b": 2}
    result = bridge.map_positional_args_to_kwargs(flexible, (1, 3, 4, 5), kwargs)
    assert result == dict(a=1, b=2, c=3, rest=[4, 5]) and kwargs == {"b": 2}
    errors = []
    for args, named in [((1, 2, 3), {}), ((1,), {"a": 2})]:
        try:
            bridge.map_positional_args_to_kwargs(tool, args, named)
        except TypeError as exc:
            errors.append(str(exc))
    assert len(errors) == 2
    return result, errors


def contexts(bridge):
    import msgspec
    from gscore_sdk.wire.messages import Event, Message
    from gscore_sdk.wire.rpc_frames import ToolContextDTO
    from gsuid_core.ai_core.models import ToolContext

    assert bridge.serialize_tool_context(SimpleNamespace(deps=object())) == ToolContextDTO()
    event = Event(user_id="actor", content=[Message("text", "例"), Message("image", b"sample")])
    ctx = ToolContext(ev=event, bot=object(), parent_session_id="s", allow_user_outbound=False,
                      create_by="fixture", extra=dict(source="例", act_as_user_id="actor", private="omit",
                      mcp_image_ids=[object()], run_sent_texts={"one"}, async_dispatch_uids=frozenset({3})))
    plain = bridge.serialize_tool_context(ctx)
    assert plain.has_bot and not plain.allow_user_outbound and not plain.plan_task_id
    assert json.loads(plain.extra_json) == dict(source="例", act_as_user_id="actor",
                                               run_sent_texts=["one"], async_dispatch_uids=["3"])
    from gsuid_core.ai_core.planning import runtime

    plan = runtime.PlanRunContext("task", root_task_id="root", artifact_workspace=Path("workspace"),
                                  owner_user_id="actor", scope_key="scope")
    token = runtime.bind_plan_context(plan)
    try:
        wrapped = bridge.serialize_tool_context(SimpleNamespace(deps=ctx))
        assert wrapped.plan_task_id == "task" and wrapped.plan_workspace == "workspace"
    finally:
        runtime.reset_plan_context(token)
    assert bridge.serialize_tool_context(ctx) == plain
    return msgspec.to_builtins(plain), msgspec.to_builtins(wrapped)


def patches(bridge):
    extra = dict(source="original", run_sent_texts=["sent"], mcp_image_ids=["a"])
    for raw in ("", "{}", "{", "[]", '{"source":"changed","private":"omit","direct_user_sent":1}'):
        bridge.merge_extra_patch(extra, raw)
    assert extra == dict(source="original", run_sent_texts=["sent"], mcp_image_ids=["a"])
    patch = dict(mcp_image_ids=["b", "a", 3], run_sent_texts=["sent", 2],
                 async_dispatch_uids=[4, 4], direct_user_sent=True)
    bridge.merge_extra_patch(extra, json.dumps(patch))
    bridge.merge_extra_patch(extra, '{"direct_user_sent":false}')
    assert extra["direct_user_sent"] is True and extra["mcp_image_ids"] == ["a", "b"]
    assert extra["async_dispatch_uids"] == {"4"} and extra["run_sent_texts"] == {"sent", "2"}
    normalized = {k: sorted(v) if isinstance(v, set) else v for k, v in extra.items()}
    return sorted(bridge.ALLOWED_EXTRA_PATCH_KEYS), normalized


def catalogs(bridge):
    import msgspec
    from gscore_sdk.wire import catalog as c

    pending = bridge.pending_ai_catalog_store
    assert isinstance(pending, bridge.PendingAiCatalogStore) and not pending.list_plugins()

    def sample(value):
        triggers = [c.TriggerSpec(k, "svc", "fixture", "command", value, to_ai_doc=doc)
                    for k, doc in [("keep", " AI "), ("empty", "  "), ("absent", None)]]
        return c.PluginCatalog(
            "fixture", svs=[c.SvSpec("svc", "fixture", triggers=triggers)],
            tools=[c.ToolSpec("first", "fixture", value), c.ToolSpec(value, "fixture", "")],
            entities=[c.EntitySpec("entity", "fixture", "title", value)],
            image_entities=[c.ImageEntitySpec("image", "fixture", value)],
            aliases=[c.AliasSpec("scope", "alias", "target")],
            agent_nodes=[c.AgentNodeSpec("node", value, "")],
            skills=[c.SkillMetaSpec("fixture", "skill", value)], tool_packs={"pack": [value]},
        )

    # Only the owning plugin can publish to the live catalog. Test mixed
    # plugin names on an independent collection, as an SDK consumer would.
    store = bridge.PendingAiCatalogStore()
    store.save_catalog(c.PluginCatalog("empty"))
    store.save_catalog(sample("old"))
    store.save_catalog(c.PluginCatalog("second", tool_packs={"test": ["item"]}))
    store.save_catalog(sample("new"))
    assert store.list_plugins() == ["fixture", "second"]
    store.remove_plugin("second")
    merged, = store.pop_all()
    assert [t.name for t in merged.tools] == ["first", "old", "new"] and merged.tools[0].description == "new"
    assert [t.trigger_id for t in merged.to_ai_triggers] == ["keep"] and not store.list_plugins()
    assert not pending.list_plugins()
    pending.save_catalog(sample("old"))
    pending.save_catalog(sample("new"), replace=True)
    assert pending.list_plugins() == ["fixture"]
    replaced, = pending.pop_all()
    assert [t.name for t in replaced.tools] == ["first", "new"]
    return msgspec.to_builtins(merged), msgspec.to_builtins(replaced)


def public_packages():
    from gsuid_core.ai_core import capability_agents, image_understand

    result = {}
    for package in (capability_agents, image_understand):
        names = list(package.__all__)
        assert names and all(callable(getattr(package, name)) for name in names)
        result[package.__name__] = names
    return result


def decoded_context(loader):
    from gscore_sdk.wire.codec import event_to_wire
    from gscore_sdk.wire.messages import Event
    from gscore_sdk.wire.rpc_frames import ToolContextDTO
    from gsuid_core.runtime_bridge import worker_proxies as worker, worker_shim as shim

    event = Event(user_id="author", text="例")
    dto = ToolContextDTO(ev=event_to_wire(event), has_bot=True, allow_user_outbound=False,
                         parent_session_id="parent", extra_json='{"notes": [1, 3]}', create_by="test")
    decoded = shim.build_worker_run_context(None, dto, invoke_id="read")
    assert type(decoded) is worker.WorkerRunContext and type(decoded.deps) is shim.WorkerToolContext
    assert decoded.deps.ev.user_id == "author" and decoded.deps.ev.text == "例"
    assert decoded.deps.bot is None and not decoded.deps.allow_user_outbound and not decoded.messages
    assert decoded.deps.parent_session_id == "parent" and decoded.deps.create_by == "test"
    assert decoded.deps.extra == {"notes": [1, 3]}
    dto.has_bot, dto.allow_user_outbound = False, True
    detached = worker.build_worker_run_context(None, dto, invoke_id="detach")
    assert detached.deps.bot is None and detached.deps.allow_user_outbound
    assert detached.deps.extra is not decoded.deps.extra and detached.messages is not decoded.messages
    dto.extra_json = "{"
    try:
        worker.build_worker_run_context(None, dto, invoke_id="invalid")
    except json.JSONDecodeError:
        pass
    else:
        raise AssertionError("invalid tool payload accepted")
    dto.extra_json, dto.has_bot = "{}", True
    try:
        worker.build_worker_run_context(None, dto, invoke_id="outbound")
    except RuntimeError as exc:
        assert str(exc) == "WorkerRuntimeState is not initialized"
    else:
        raise AssertionError("wire context issued an outbound bot")

    point = worker.WorkerScoredPoint("point", 0.75, {"value": "test"})
    artifact = shim.WorkerArtifactRef("artifact", "note.txt", 8)
    for obj, cls in [(point, shim.WorkerScoredPoint), (artifact, worker.WorkerArtifactRef)]:
        assert type(obj) is cls
        assert all(obj[k] == v for k, v in vars(obj).items())
        try:
            obj["missing"]
        except KeyError:
            pass
        else:
            raise AssertionError("unknown field accepted")
    return decoded.deps.extra, vars(point), vars(artifact)


async def worker_bindings():
    import asyncio
    from gsuid_core.runtime_bridge import worker_proxies as worker, worker_shim as shim

    def current():
        plan = shim.get_worker_plan_ctx()
        return (plan.task_id if plan else "", worker.get_current_trace_id(),
                shim.is_catalog_capture_suppressed(), worker.current_ai_mock_ctx())

    async def nested(name, suppress):
        before = current()
        task = shim.WorkerPlanContext(name, owner_user_id=name)
        assert isinstance(task, worker.WorkerPlanContext) and task.allowed_write_roots == []
        plan = worker.bind_worker_plan_ctx(task)
        trace = shim.set_worker_invoke_ctx(name, "trace-" + name)
        capture = shim.set_suppress_catalog_capture(suppress)
        mock = worker.bind_ai_mock_ctx({"data": [name]})
        try:
            await asyncio.sleep(0)
            reading = current()
            assert reading == (name, "trace-" + name, suppress, {"data": [name]})
            assert shim.get_worker_plan_ctx() is task
        finally:
            shim.reset_ai_mock_ctx(mock)
            shim.reset_suppress_catalog_capture(capture)
            worker.reset_worker_invoke_ctx(trace)
            shim.reset_worker_plan_ctx(plan)
        assert current() == before
        return reading

    initial = current()
    assert initial == ("", "", False, None)
    result = await asyncio.gather(nested("first", True), nested("second", False))
    assert current() == initial
    return result


async def check(loader):
    from gsuid_core.runtime_bridge import ai_bridge as bridge

    from contracts.ai.ai_channel_contract import probes as channel_probes

    names = probes()[0][2].split() + channel_probes()[0][2].split()
    assert set(bridge.__all__) == {name for name in names if "." not in name}
    return dict(exports=public_packages(), decoded=decoded_context(loader), bindings=await worker_bindings(),
                protocol=str(signature(bridge.RemoteRpcCaller.__call__)), validation=validation(bridge),
                arguments=arguments(bridge), contexts=contexts(bridge), patches=patches(bridge),
                catalogs=catalogs(bridge))


async def exercise(side, worker):
    sys.addaudithook(offline)
    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
        return await check(False)
    sys.path.insert(0, str(worker))
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from sayu_compat import install
    from service_settings import management_scope

    data = Path.cwd() / "data"
    install("fixture", "", data, source_root=Path.cwd(), runtime_mode="package")
    runtime = PluginRuntime(data)
    runtime.install(Path.cwd(), "fixture")
    try:
        with management_scope(writable=True):
            report = await check(True)
        from gsuid_core.runtime_bridge import ai_bridge as bridge, worker_proxies, worker_shim
    finally:
        await runtime.stop()
    for call in (bridge.pending_ai_catalog_store.list_plugins, lambda: bridge.serialize_tool_context(None),
                 worker_proxies.get_current_trace_id, worker_shim.get_worker_plan_ctx):
        try:
            call()
        except Unsupported:
            continue
        raise AssertionError("retired AI bridge remained callable")
    return report


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
