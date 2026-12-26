"""Compose local conversation helpers with the worker's existing history scope."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


DIGESTS = {
    "async_delivery.py": "af2cce52de52e3d124ae94ae743a9a73381a518db15944576b50032bfe84dd34",
    "background_tools.py": "a521177d492fe5e3451a4aa3f66ae592f21d9f5a179ba08f02a7d12437944da5",
    "followup_window.py": "fac2da7194cfdf70b065afe5baad80b6fe8ae6094538c3594e6fe9065e8d0020",
    "buildin_tools/control_tools.py": "a6aa8c8eb522db77a94473567a351765a19cf0611ff771c59948e349880b108a",
    "buildin_tools/chat_history.py": "67ad76cdc1f176990a9ac2b94d964c80ba393f2c67a8d5a4f66e9eee175a6e3b",
    "thread_view.py": "4817da37d06b3db86c53e0114759575c5efc1030ea9382bb33aec5a844ee2cdb",
    "evidence/render.py": "36e69bf04b9128cfea815520ceedb62fcfd74cfca146cba5ce156226e4bb940a",
    "evidence/store.py": "39f13d0362907eddc949273e49e86702482353eb077caadb52cc6112babcadb8",
    "inbox/__init__.py": "984738c8d17c34cb699b639c378aec37a8e7391651907135e6c906be2521eadc",
    "inbox/blocks.py": "3d20cb774819f1b1b47703c154f1de2a1ddc5ae67ea384c219e442cbd07a7519",
    "inbox/turn.py": "be875b48d3e2f4cd61cc858ce698a59d5775266882beb2ab056effcc2b37f4e1",
    "inbox/scheduler.py": "3eed260c8ddddb814204c7f7f945e1e59b7596c77a396e68bec5aaa583225c37",
    "session_registry.py": "5e8029f14d3d202e931bcc48fdc1dd40d40a7b276d605bef44e3aa9e10305713",
}


def _private_tables(data, tables):
    """Make process-wide native dictionaries local to the active history partition."""
    tree = ast.parse(data)
    if "_stores" in tables:
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "EvidenceStore")
        tree.body.insert(tree.body.index(cls), ast.parse(
            "from plugin_ai.conversation import ScopedEvidence as _ScopedEvidence"
        ).body[0])
        cls.bases.append(ast.Name(id="_ScopedEvidence"))
    for fn in tree.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        used = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)} & tables
        if not used:
            continue
        # Keep the native initial value as a template. _states, _gate_stats
        # and _stores are ordinary mappings, never populated outside this scope.
        declarations = "from plugin_ai.conversation import table as _table\n"
        for name in sorted(used):
            declarations += f"{name} = _table(__name__, {name!r}, globals()[{name!r}])\n"
        start = int(ast.get_docstring(fn) is not None)
        fn.body[start:start] = ast.parse(declarations).body
    return ast.unparse(tree).encode()


def _tools(data, name, declarations):
    if name.endswith("control_tools.py"):
        data = declarations(data, """from __future__ import annotations
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from pydantic_ai import RunContext
""", "list_plugin_commands")
    tree = ast.parse(data)
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "pydantic_ai":
            # The SDK context is a postponed annotation. Introspection when
            # installed still resolves the real type.
            pos = tree.body.index(node)
            tree.body[pos:pos+1] = ast.parse("""
from importlib.util import find_spec as _find_spec
if _find_spec("pydantic_ai") is not None:
    from pydantic_ai import RunContext
""").body
            break
    return ast.unparse(tree).encode()


def _scope_service(data, scheduler):
    """Keep native queue/turn semantics, with one registry per history partition."""
    tree = ast.parse(data)
    service = "InboxScheduler" if scheduler else "AISessionRegistry"
    for node in tree.body:
        name = getattr(node, "name", "")
        if name == "get_ai_session_registry":
            node.body = ast.parse("return _service(AISessionRegistry)").body
        elif name == "get_inbox_scheduler":
            node.body = ast.parse("return _service(_new_scheduler)").body
        elif name == "set_turn_runner":
            node.body[:0] = ast.parse("""
from plugin_bindings import _current as _owner
from service_settings import _grant
grant = _grant.get()
if _owner.get() is not None or grant is None or not grant.writable:
    raise _Unsupported("turn runner registration requires plugin initialization")
""").body
        elif name == service:
            _scope_methods(node)
    tree.body.extend(ast.parse("""
from plugin_ai.conversation import current as _current, service as _service
""").body)
    if scheduler:
        tree.body.extend(ast.parse("""
def _new_scheduler():
    return InboxScheduler(clock=time.time, sleep=asyncio.sleep, runner=_dispatch_turn)
""").body)
    return ast.unparse(ast.fix_missing_locations(tree)).encode()


def _scope_methods(cls):
    for fn in cls.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        start = int(ast.get_docstring(fn) is not None)
        if fn.name == "__init__":
            fn.body[start:start] = ast.parse("self._scope = _current()").body
            if cls.name == "AISessionRegistry":
                fn.body.extend(ast.parse("self._scope.shutdown.callback(self.shutdown_all)").body)
        elif not fn.name.startswith("_"):
            fn.body[start:start] = ast.parse("self._scope.require_current()").body
        elif fn.name == "_run_turn":
            fn.body[start:] = [ast.With(
                items=[ast.withitem(ast.parse("self._scope.enter()", mode="eval").body)],
                body=fn.body[start:],
            )]
        for n in ast.walk(fn):
            if isinstance(n, ast.Call) and ast.unparse(n.func) == "asyncio.create_task":
                n.func = ast.parse("self._scope.start", mode="eval").body
            elif isinstance(n, ast.Call) and ast.unparse(n.func) == "get_history_manager":
                # Native maintenance and settling run after the initiating
                # command. Only this partition's original history may be read.
                n.func = ast.parse("self._scope.history", mode="eval").body
            elif isinstance(n, ast.Try) and fn.name == "_cleanup_loop":
                n.handlers.insert(0, ast.ExceptHandler(type=ast.Name(id="_Unsupported"), body=[ast.Raise()]))


def _delivery(data):
    """The worker's command connection is not an independently usable socket."""
    tree = ast.parse(data)
    tree.body.extend(ast.parse("from plugin_ai.conversation import independent_channel as _live").body)
    for fn in tree.body:
        if getattr(fn, "name", "") not in {"has_live_async_channel", "resolve_live_bot"}:
            continue
        for node in ast.walk(fn):
            if not isinstance(node, ast.Compare):
                continue
            if ast.unparse(node.comparators[0]) == "gss.active_bot":
                # Command-only and retained adapters must not accept detached work.
                node.left = ast.Call(func=ast.Name("_live"), args=[ast.parse(
                    f"gss.active_bot.get({ast.unparse(node.left)})", mode="eval"
                ).body], keywords=[])
                node.ops, node.comparators = [ast.Is()], [ast.Constant(True)]
            elif ast.unparse(node.left) in ("bot.bot.bot", "fallback_bot.bot.bot"):
                node.left = ast.Call(func=ast.Name("_live"), args=[node.left.value], keywords=[])
                node.ops, node.comparators = [ast.Is()], [ast.Constant(True)]
    return ast.unparse(tree).encode()


def _background(data):
    tree = ast.parse(data)
    tree.body.extend(ast.parse("from plugin_ai.conversation import tool_scope as _tool_scope").body)
    run = next(n for n in tree.body if getattr(n, "name", "") == "run_with_background_grace")
    key = next(n for n in run.body if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "key")
    run.body[run.body.index(key):run.body.index(key)] = ast.parse("""
if not should_detach_background(deps):
    raise _Unsupported("a detached tool needs an independent delivery channel")
_scope = _tool_scope(deps)
""").body
    # Keep native cancellation by plugin name. Deduplication also needs the
    # history partition, since bot or adapter IDs need not occur in native keys.
    key.value = ast.parse(f"str(id(_scope)) + ':' + {ast.unparse(key.value)}", mode="eval").body
    for node in ast.walk(run):
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "asyncio.create_task":
            node.func = ast.parse("_scope.start", mode="eval").body
    return ast.unparse(tree).encode()


def add_conversation_api(files, declarations, guarded):
    for name, digest in DIGESTS.items():
        data = verified_source(REFERENCE, "gsuid_core/ai_core/" + name, digest, commit=COMMIT)
        if name == "async_delivery.py":
            data = _delivery(data)
        elif name == "background_tools.py":
            data = _background(data)
        elif name == "followup_window.py":
            data = _private_tables(data, {"_states", "_gate_stats"})
        elif name == "evidence/store.py":
            data = _private_tables(data, {"_stores"})
        elif name in ("session_registry.py", "inbox/scheduler.py"):
            data = _scope_service(data, name == "inbox/scheduler.py")
        elif name.startswith("buildin_tools/"):
            data = _tools(data, name, declarations)
        code = guarded(data, name)
        compile(code, name, "exec")
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        files["plugin_ai_resources/" + name] = notice.encode() + code
