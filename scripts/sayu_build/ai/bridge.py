"""Project a caller-supplied SDK catalog onto the current worker's AI registry."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


_SHA256 = "7e200cd467833b7f166b5eab787d210e10cdb646c9381c598a83eb710d36dae3"


def _capture_callbacks(mount):
    # Native loop defaults capture the current spec, validator and permission
    # check. Move them into closures so direct calls and **kwargs from the wire
    # cannot replace them. Keep public parameters and their defaults intact.
    callbacks = {"_remote_tool_fn", "_remote_trigger_tool", "_remote_check",
                 "_prepare", "_check_remote_sv", "_resolve_pm"}
    for loop in mount.body:
        if not isinstance(loop, ast.For):
            continue
        for index in reversed(range(len(loop.body))):
            fn = loop.body[index]
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or fn.name not in callbacks:
                continue
            args = fn.args
            factory, assign = ast.parse(f"""
def _capture():
    return {fn.name}
{fn.name} = _capture()
""").body
            while args.args and args.args[-1].arg.startswith("_"):
                factory.args.args.insert(0, args.args.pop())
                factory.args.defaults.insert(0, args.defaults.pop())
            assert all(param.arg.startswith("_") for param in args.kwonlyargs)
            factory.args.kwonlyargs, args.kwonlyargs = args.kwonlyargs, []
            factory.args.kw_defaults, args.kw_defaults = args.kw_defaults, []
            factory.body.insert(0, fn)
            loop.body[index:index + 1] = [factory, assign]


def _catalog(tree):
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        start = int(ast.get_docstring(fn) is not None)
        if fn.name == "mount_remote_ai_catalog":
            fn.body[start:start] = ast.parse("_channel.change(catalog.plugin_name)").body
        elif fn.name in ("save_catalog", "remove_plugin", "pop_all"):
            # A standalone SDK store is just a local collection. Only the
            # exported instance feeds pending catalogs to the live registry.
            owner = {"save_catalog": "catalog.plugin_name", "remove_plugin": "plugin_name",
                     "pop_all": "_ports.owner(None)"}[fn.name]
            fn.body[start:start] = ast.parse(f"""
if self is pending_ai_catalog_store:
    _channel.change({owner})
""").body
        elif fn.name == "replay_pending_ai_catalogs":
            fn.body[start:start] = ast.parse("""
for name in pending_ai_catalog_store.list_plugins():
    _channel.change(name)
""").body
        elif fn.name == "unmount_remote_ai_catalog":
            fn.body[start:start] = ast.parse("_channel.revoke(plugin_name)").body
        elif fn.name == "_mount_ai_state":
            # Replacement must revoke the old channel *before* capturing a
            # fresh generation for all the new callbacks.
            assert ast.unparse(fn.body[start].test) == "replace"
            fn.body[start + 1:start + 1] = ast.parse("rpc_call = _channel.bind(plugin_name, rpc_call)").body
            _capture_callbacks(fn)
        elif fn.name == "_remote_tool_fn":
            fn.body[start:start] = ast.parse("_check_context(ctx, _spec.pm)").body
        elif fn.name in ("_remote_check", "_remote_trigger_tool", "_prepare"):
            fn.body[start:start] = ast.parse("_check_context(ctx)").body
        elif fn.name == "_invoke_tr":
            index = next(i for i, n in enumerate(fn.body)
                         if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "invoke_id")
            fn.body[index:index] = ast.parse(
                "_check_trigger(SL.lst.get(_trig.sv_name), run_ctx, fake_ev)"
            ).body
        elif fn.name == "_is_allowed_plugin_image_entity_path":
            fn.body[start:start] = ast.parse("_channel.image(plugin_name, raw_path.strip())").body
        elif fn.name == "_validate_local_image_path_sync":
            fn.body[start:start] = ast.parse("_ports.check_path(plugin_name, cleaned)").body


def _rpc(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module == "gsuid_core.utils.plugins_update.api":
                node.module = "gsuid_core._registry_scope"
            elif node.module == "gsuid_core.ai_core.planning.workspace":
                node.names = [alias for alias in node.names if alias.name != "ARTIFACT_ROOT"]
        elif isinstance(node, ast.Assign) and ast.unparse(node.value) in {
            "(plugin_name, tid)", "(plugin_name, raw_tid)",
        }:
            node.value = ast.Call(ast.parse("_channel.slot", mode="eval").body, node.value.elts, [])
        elif isinstance(node, ast.AsyncFunctionDef):
            owner = {"handle_host_ai_service_rpc": "plugin_name",
                     "handle_sync_knowledge_rpc": "authenticated_plugin"}.get(node.name)
            if owner:
                start = int(ast.get_docstring(node) is not None)
                node.body[start:start] = ast.parse(f"{owner} = _ports.owner({owner})").body
        elif isinstance(node, ast.Call):
            call = ast.unparse(node.func)
            if call == "require_ai_enabled":
                node.func = ast.parse("_channel.service", mode="eval").body
            elif call == "asyncio.to_thread":
                node.func = ast.parse("_ports.run_io", mode="eval").body
            elif call == "ARTIFACT_ROOT.resolve":
                node.func = ast.parse("_artifact_root().resolve", mode="eval").body


def add_bridge_api(files, guarded):
    path = "runtime_bridge/ai_bridge.py"
    tree = ast.parse(verified_source(REFERENCE, "gsuid_core/" + path, _SHA256, commit=COMMIT))
    _catalog(tree)
    _rpc(tree)
    tree.body.extend(ast.parse("""
from gsuid_core.runtime_bridge import _ports
from plugin_ai.channel import CatalogChannel, check_context as _check_context, check_trigger as _check_trigger
from plugin_ai.planning import _root as _artifact_root
_channel = CatalogChannel(_ports)
""").body)
    data = guarded(ast.unparse(tree), path)
    compile(data, path, "exec")
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
    files["runtime_views/ai_bridge.py"] = notice.encode() + data + b"\n"
