"""Bind pinned AI operations and lazy exports to the active worker generation."""

import ast

from sayu_build.ai import declarations
from sayu_build.syntax import prepend, propagate_unsupported, unsupported

GUARD_IMPORTS = (
    "from gsuid_core.ai_core import check_active as _check_active, resume as _resume\n"
    "from port_errors import Unsupported as _Unsupported"
)


def _local_execution(fn):
    """Keep native checks, timeouts, health and result handling for a direct call."""
    # ToolReturn is optional for the basic worker. Compare against the actual
    # SDK class when supplied, without loading an SDK merely to handle text.
    sdk = next(n for n in fn.body if isinstance(n, ast.ImportFrom) and n.module == "pydantic_ai")
    fn.body.remove(sdk)
    # Let GsCore decide when to run inline. A command-only transport is
    # never an independent delivery channel, even while it is connected.
    inner = next(n for n in fn.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_execute_post_approval")
    inline = next(n for n in inner.body if isinstance(n, ast.If) and ast.unparse(n.test) == "not ran_in_bg_grace")
    result = next(n for n in inner.body if isinstance(n, ast.If) and ast.unparse(n.test) == "isinstance(raw_result, ToolReturn)")
    # The callback itself may have performed the first lazy SDK import.
    inner.body.insert(inner.body.index(result), ast.parse(
        'ToolReturn = getattr(sys.modules.get("pydantic_ai.messages"), "ToolReturn", ())'
    ).body[0])
    # Both reply routes and private state grants belong to the calling task.
    # Apply the deadline there. Never hand either grant to a child task.
    timed = next(n for n in inline.body if isinstance(n, ast.If) and ast.unparse(n.test) == "timeout is None")
    original = timed.orelse
    timeout_handler = next(n for n in original if isinstance(n, ast.Try)).handlers[0]
    expired = next(n for n in timeout_handler.body if isinstance(n, ast.If) and "_task.done" in ast.unparse(n.test))
    local = ast.parse("""
if current_reply() is not None or has_task_owner():
    limit = asyncio.timeout(timeout)
    try:
        async with limit:
            if timeout <= 0:
                await asyncio.sleep(0)
            raw_result = await _invoke()
    except asyncio.TimeoutError as inner_exc:
        pass
""").body[0]
    # Retain the two distinct native messages for inner and wrapper timeouts.
    local.body[-1].handlers[0].body = [
        n for n in timeout_handler.body
        if not (isinstance(n, ast.Expr) and "_drop_running_task" in ast.unparse(n))
    ]
    branch = local.body[-1].handlers[0].body
    branch[branch.index(expired)] = ast.If(test=ast.parse("not limit.expired()", mode="eval").body,
                                           body=expired.body[1:], orelse=[])
    local.orelse = original
    timed.orelse = [local]
    inner.body[:0] = ast.parse("""
from target_transport import current_reply
from plugin_ai.store import has_task_owner
""").body
    approval = next(n for n in fn.body if isinstance(n, ast.If) and ast.unparse(n.test).startswith("approval in"))
    fn.body[fn.body.index(approval)] = ast.parse("""
if approval is not None:
    raise _Unsupported('tool approval requires an authorized host')
""").body[0]


def guarded(data, name):
    """Bind registry calls and delayed decorators to the originating worker."""
    tree = ast.parse(data)
    prepend(tree, GUARD_IMPORTS)
    if name == "register.py":
        prepend(tree, "from gsuid_core.ai_core import check_local_tools as _check_tools")
    for node in ast.walk(tree):
        if isinstance(node, ast.Await) and (name.startswith(("web_search/", "migrations/", "runtime_bridge/")) or name in (
            "register.py", "startup.py", "trigger_bridge.py", "delivery.py",
            "tool_risk.py", "tool_safety.py", "buildin_tools/call_tool.py",
            "background_tools.py", "async_delivery.py",
            "command_aside/capture.py", "hooks/dispatch.py", "kits/compose.py", "kits/__init__.py",
            "agent_node/semantic_routing.py", "configs/provider_router.py", "meme/filter.py", "meme/selector.py",
            "configs/openai_wire.py", "configs/anthropic_wire.py", "configs/models.py",
            "journal/manager.py",
            "rag/base.py", "rag/reranker.py", "control/policy_ring.py",
            "web_http.py", "planning/context.py", "planning/pocket_planner.py", "mcp/bind_command.py",
            "handle_ai.py", "capability_agents/runner.py",
            "buildin_tools/subagent.py", "buildin_tools/self_info.py", "self_cognition.py", "cognition/distill.py",
            "buildin_tools/scheduler.py", "scheduled_task/executor.py", "scheduled_task/startup.py",
            "buildin_tools/approval_tools.py", "buildin_tools/web_search.py", "buildin_tools/web_fetch.py",
            "buildin_tools/skill_tools.py", "buildin_tools/skill_installer.py",
            "proactive/emitter.py", "proactive/policy.py", "proactive/speak.py",
            "heartbeat/decision.py", "heartbeat/inspector.py", "autonomy/micro_arc.py", "autonomy/observer.py",
            "ai_router.py", "context_assembly.py", "persona/homeostasis.py", "persona/presence.py",
            "persona/processor.py", "persona/resource.py", "persona/mood.py", "persona/bundle.py",
            "mcp/utils.py", "multimodal/asr.py", "multimodal/video.py", "multimodal/document.py",
            "multimodal/payload.py", "multimodal/inbound_prepare.py", "web_fetch/url_safety.py",
        )):
            # A stopped callback must not resume into another generation's
            # registry, send its result, or proceed from prepare to execution.
            node.value = ast.Call(func=ast.Name(id="_resume"), args=[node.value], keywords=[])
        if isinstance(node, ast.Try) and (name in (
                "configs/models.py", "cognition/distill.py", "planning/context.py", "mcp/bind_command.py"
        ) or (
                name == "register.py" and isinstance(node.body[0], ast.ImportFrom)
                and node.body[0].module == "gsuid_core.ai_core.configs.ai_config")):
            # Native optional imports catch Exception. A denied host capability
            # must not turn into permission to proceed with registration.
            propagate_unsupported(node)
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if name == "startup.py" and node.name == "_init_plugin_ai_registers":
            # Only the legacy hooks and the in-process SDK catalog belong to
            # this generation. GsCore's own child processes have no YGL grant.
            remote = node.body[-1]
            if not isinstance(remote, ast.If) or "gsuid_core.runtime_bridge.supervisor" not in ast.unparse(remote.test):
                raise ValueError("native AI worker registration phase changed")
            node.body.pop()
            node.body[:0] = ast.parse("_check_active()\nif not is_ai_enabled(): return").body
        elif name == "register.py" and node.name in ("wrapped_tool", "_call_with_ctx", "_prepare"):
            # A tool can be disabled while its asynchronous permission check runs.
            node.body[:0] = ast.parse("_check_tools()").body
            if node.name == "_prepare":
                # Native predicate failures default to visible. A retired callback
                # or a denied capability cannot grant visibility.
                attempt = next(n for n in node.body if isinstance(n, ast.Try))
                propagate_unsupported(attempt)
        elif name == "gate.py" and node.name == "require_ai_enabled":
            prepend(node, "_check_active()")
            node.body.extend(unsupported("external AI capabilities require a host backend"))
        elif node.name == "_import_builtin_kits":
            prepend(node, "_check_active()")
        elif node.name == "user_has_active_schedules":
            node.body[1:1] = ast.parse("""
_check_active()
from plugin_ai.store import owner
if user_id != owner().actor:
    raise _Unsupported("foreign schedule query")
""").body
        elif ((node in tree.body and not node.name.startswith("_"))
              or (name == "runtime_bridge/ai_bridge.py" and node.name in (
                  "save_catalog", "remove_plugin", "pop_all", "list_plugins"
              ))
              or node.name in ("_get_current_date", "_invoke")
              or (name in ("configs/provider_router.py", "quota_guard.py") and not node.name.startswith("_"))
              or (name == "tool_safety.py" and isinstance(node, ast.AsyncFunctionDef))
              or (name == "rag/tool_lexical.py" and node.name in ("__init__", "rebuild", "size", "scores"))
              or (name == "rag/shell.py" and node.name in ("_sync", "_async", "__getattr__"))
              or (name == "rag/__init__.py" and node.name == "__getattr__")
              or (name in ("mcp/__init__.py", "multimodal/__init__.py") and node.name == "__getattr__")
              or node.name == "decorator" or (name == "kits/base.py" and node.name == "unregister")
              or (name == "agent_node/tool_scope.py" and node.name == "tool_enabled")):
            if node.name == "execute_guarded_tool":
                _local_execution(node)
            prepend(node, "_check_active()")
    return ast.unparse(tree).encode()


def lazy_exports(data, name, public):
    """Keep native lazy imports for reviewed exports bound to this generation."""
    body = ast.parse(data).body
    export_map = next(n for n in body if isinstance(n, ast.AnnAssign)
                      and n.target.id == "_EXPORTS")
    exports = ast.literal_eval(export_map.value)
    native = next(ast.literal_eval(n.value) for n in body
                  if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "__all__")
    if set(native) != set(public.split()):
        raise ValueError(f"review the exported names in {name}")
    subset = {key: exports[key] for key in native}
    return guarded(declarations(data, f"""import importlib
_EXPORTS = {subset!r}
__all__ = list(_EXPORTS)
""", "__getattr__"), name)
