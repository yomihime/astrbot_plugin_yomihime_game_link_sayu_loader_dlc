"""Compare local AI catalog buffering, argument validation and tool wire data."""

from inspect import signature
import json
from pathlib import Path
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from native_contract import offline  # noqa: E402
from paired_worker import compare  # noqa: E402


def probes(script="scripts/ai_bridge_contract.py"):
    return (("runtime_bridge.ai_bridge", script, (
        "ALLOWED_EXTRA_PATCH_KEYS PendingAiCatalogStore RemoteRpcCaller build_validator_from_json_schema "
        "map_positional_args_to_kwargs merge_extra_patch pending_ai_catalog_store serialize_tool_context "
        "RemoteRpcCaller.__call__ PendingAiCatalogStore.__init__ PendingAiCatalogStore.save_catalog "
        "PendingAiCatalogStore.remove_plugin PendingAiCatalogStore.pop_all PendingAiCatalogStore.list_plugins"
    )),)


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

    store = bridge.pending_ai_catalog_store
    assert isinstance(store, bridge.PendingAiCatalogStore) and not store.list_plugins()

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

    store.save_catalog(c.PluginCatalog("empty"))
    store.save_catalog(sample("old"))
    store.save_catalog(c.PluginCatalog("second", tool_packs={"test": ["item"]}))
    store.save_catalog(sample("new"))
    assert store.list_plugins() == ["fixture", "second"]
    store.remove_plugin("second")
    merged, = store.pop_all()
    assert [t.name for t in merged.tools] == ["first", "old", "new"] and merged.tools[0].description == "new"
    assert [t.trigger_id for t in merged.to_ai_triggers] == ["keep"] and not store.list_plugins()
    local = bridge.PendingAiCatalogStore()
    local.save_catalog(sample("old"))
    local.save_catalog(sample("new"), replace=True)
    replaced, = local.pop_all()
    assert [t.name for t in replaced.tools] == ["first", "new"]
    return msgspec.to_builtins(merged), msgspec.to_builtins(replaced)


def check(loader):
    from gsuid_core.runtime_bridge import ai_bridge as bridge

    if loader:
        assert set(bridge.__all__) == {name for name in probes()[0][2].split() if "." not in name}
        assert not hasattr(bridge, "mount_remote_ai_catalog")
        assert not hasattr(bridge, "handle_host_ai_service_rpc")
    return dict(protocol=str(signature(bridge.RemoteRpcCaller.__call__)), validation=validation(bridge),
                arguments=arguments(bridge), contexts=contexts(bridge), patches=patches(bridge),
                catalogs=catalogs(bridge))


async def exercise(side, worker):
    sys.addaudithook(offline)
    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
        return check(False)
    sys.path.insert(0, str(worker))
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from sayu_compat import install

    data = Path.cwd() / "data"
    install("fixture", "", data)
    runtime = PluginRuntime(data)
    runtime.install(Path.cwd(), "fixture")
    try:
        report = check(True)
        from gsuid_core.runtime_bridge import ai_bridge as bridge
    finally:
        await runtime.stop()
    for call in (bridge.pending_ai_catalog_store.list_plugins, lambda: bridge.serialize_tool_context(None)):
        try:
            call()
        except Unsupported:
            continue
        raise AssertionError("retired AI bridge remained callable")
    return report


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
