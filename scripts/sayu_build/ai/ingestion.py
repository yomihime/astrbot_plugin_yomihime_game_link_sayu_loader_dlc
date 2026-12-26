"""Pinned offline window processing and the private plugin knowledge index."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


DIGESTS = {
    "memory/ingestion/__init__.py": "e26146a75d7ea89de7350fa4459ab501eeb06b01933f8890813c50a772be84c3",
    "memory/ingestion/worker.py": "25233626f38e9528d1b7ffaff5c00bc151eeba196b7f69d0b04dcc3ff409e8c4",
    "memory/ingestion/window_router.py": "7fbf0f9c3d1e8b7e73b47e669fbe12298cb562c3a589ced3b4290799ca66a92c",
    "memory/ingestion/algebra.py": "c2b046a2add44a9aea47f3b20b060c60652b526f012290cd354282f18634afc1",
    "memory/prompts.py": "dd0476a1dfef9ce29726ddca6aa5b06b646497e306b7e63f00ea25edb510b011",
    "cognition/__init__.py": "d57ceada98030bcc86298ee57115ddc63407b4d246bf79aaec127bbf47bf1e95",
}


def source(name):
    return verified_source(REFERENCE, "gsuid_core/ai_core/" + name, DIGESTS[name], commit=COMMIT)


def _get(tree, name):
    return next(n for n in tree.body if getattr(n, "name", "") == name)


def _imports(tree, code):
    pos = next(i for i, n in enumerate(tree.body) if getattr(n, "module", "") == "__future__")
    tree.body[pos + 1:pos + 1] = ast.parse(code).body


def _disabled_model(fn):
    # The native model factory checks the AI gate. Its caller handles
    # AIDisabledError. Do it before agent construction or task creation.
    attempt, = [s for s in fn.body if isinstance(s, ast.Try) and "GsCoreAIAgent(" in ast.unparse(s)]
    attempt.body = ast.parse("""
from gsuid_core.ai_core.gate import require_ai_enabled
require_ai_enabled("llm_model")
raise _Unsupported("memory model execution requires the host")
""").body
    fn.body = [n for n in fn.body[:fn.body.index(attempt) + 1]
               if getattr(n, "module", "") != "gsuid_core.ai_core.gs_agent"]


def _window_router(tree):
    _disabled_model(_get(tree, "route_window"))


def _algebra(tree):
    # Preserve SQL prefetch, formatting, parsing and the disabled-gate result.
    # Applying arbitrary model output would be a separate grant.
    tree.body = [n for n in tree.body if getattr(n, "name", "") not in {
        "_resolve_thread", "_resolve_target_edge", "apply_algebra_output",
    } and not (isinstance(n, ast.ImportFrom) and n.module.startswith("gsuid_core.utils.database."))]
    _imports(tree, """
from plugin_ai.ingestion import check_records as _check_records
from plugin_ai.identity import identity_session as _session
""")
    sem = _get(tree, "_semantic_prefetch_edges")
    sem.body = [n for n in sem.body if getattr(n, "module", "") != "gsuid_core.ai_core.memory.vector.ops"]
    pos = next(i for i, n in enumerate(sem.body) if isinstance(n, ast.If) and "rag_base.client" in ast.unparse(n))
    sem.body[pos + 1:] = ast.parse("raise _Unsupported('semantic prefetch requires the host')").body
    block, = [n for n in _get(tree, "_prefetch").body if isinstance(n, ast.AsyncWith)]
    block.items[0].context_expr = ast.parse("_session()", mode="eval").body
    cluster = _get(tree, "extract_cluster")
    _disabled_model(cluster)
    cluster.body[2:2] = ast.parse("_check_records(scope_key, records, write=True)").body


def _worker(tree):
    tree.body = [n for n in tree.body if not (
        isinstance(n, ast.ImportFrom) and n.module.startswith("gsuid_core.utils.database.")
    )]
    _imports(tree, """
from plugin_ai.ingestion import check_records as _check_records
from plugin_ai.identity import identity_session as _session
from plugin_ai.store import owner as _owner
""")
    ingest = _get(tree, "ingest_window")
    budget = next(n for n in ingest.body if getattr(n, "module", "") == "gsuid_core.ai_core.gs_agent")
    budget.module = "gsuid_core.ai_core.agent_run.budget_ctx"
    ingest.body[2:2] = ast.parse("_check_records(scope_key, records, write=True)").body
    touch, = [n for n in _get(tree, "_touch_thread_activity").body if isinstance(n, ast.AsyncWith)]
    touch.items = ast.parse("async with _session(write=True) as session: pass").body[0].items
    inner = _get(tree, "_ingest_window_inner")
    inner.body = [n for n in inner.body if getattr(n, "module", "") != "gsuid_core.ai_core.memory.ingestion.algebra"]
    index = next(i for i, n in enumerate(inner.body) if ast.unparse(n).startswith("route ="))
    inner.body[index + 1:index + 1] = ast.parse("""
if any(c["action"] == "extract" or c["thread_ref"] is not None for c in route["clusters"]):
    raise _Unsupported("model-backed ingestion requires the host")
""").body
    clusters = next(n for n in inner.body if isinstance(n, ast.For) and ast.unparse(n.target) == "cluster")
    assert "extract_cluster" in ast.unparse(clusters.body[-1])
    clusters.body.pop()

    cls = _get(tree, "IngestionWorker")
    cls.body = [m for m in cls.body if not (isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
                and m.name.startswith("_") and m.name != "__init__")]
    for m in cls.body:
        if not isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if m.name == "start":
            m.body = ast.parse("raise _Unsupported('background ingestion requires the host lifecycle')").body
        if m.name in ("flush_all", "request_priority_flush"):
            # A stopped native worker ignores these requests.
            m.body = [m.body[0]] + ast.parse("raise _Unsupported('background flush requires the host')").body
        if m.name == "drop_frozen_buffers":
            m.body[1:1] = ast.parse("if not self._queue.empty(): _owner(write=True)").body
        offset = int(ast.get_docstring(m) is not None)
        m.body[offset:offset] = ast.parse("_check_active()").body


def add_ingestion_api(files):
    from sayu_build.ai.cognition import _emit

    for name in DIGESTS:
        if not name.startswith("memory/"):
            continue
        tree = ast.parse(source(name))
        builder = {"worker": _worker, "algebra": _algebra, "window_router": _window_router}.get(
            name.split("/")[-1][:-3]
        )
        if builder:
            builder(tree)
        _emit(files, name[:-3], ast.unparse(tree))


def hub_models(tree, node, attachment, edge):
    tree.body[:0] = ast.parse(
        "from plugin_ai.ingestion import require_mount as _require_mount, check_attachment as _check_attachment"
    ).body
    for name in ("list_env_nodes_by_canon", "list_world_canons_in_scope"):
        _get(node, name).body[:0] = ast.parse("check_scope(scope_key)").body
    listing = _get(node, "list_by_ref_prefixes")
    listing.body[-1:] = ast.parse(f"return [check_node(row) for row in {ast.unparse(listing.body[-1].value)}]").body
    # Plugin mirrors and links to a private search result have separate
    # grants. Neither authorizes arbitrary document writes or purges.
    attachment.body = [n for n in attachment.body if not isinstance(n, ast.AsyncFunctionDef) or n.name in {
        "upsert", "list_for_node", "list_for_nodes", "find_by_refs", "list_plugin_refs", "delete_by_ids", "delete_all",
    }]
    for model in (node, edge, attachment):
        for fn in model.body:
            if isinstance(fn, ast.AsyncFunctionDef) and fn.name.startswith("delete_"):
                fn.body[:0] = ast.parse("_require_mount()").body
    _get(attachment, "upsert").body[:0] = ast.parse("""
parent = check_node(await session.get(AICogNode, node_id))
_check_attachment(parent, source, writable, ref, handle)
""").body
    _get(attachment, "delete_all").body = ast.parse(
        "raise _Unsupported('use a private knowledge rebuild to clear the index')"
    ).body
    tree.body.append(attachment)


def add_hub_api(files, data):
    from sayu_build.ai.cognition import _emit

    tree = ast.parse(data)
    tree.body = [n for n in tree.body if getattr(n, "name", "") not in {
        "attach_article_to_hub",
        "_snapshot_runtime_mount", "_restore_runtime_mount", "_run_cognition_mount_guarded",
    }]
    _imports(tree, """
from plugin_ai.ingestion import private_mount as _private_mount, reset_plugin_index as _reset_plugin_index
from plugin_ai.ingestion import web_record as _web_record
from plugin_ai.cognition import check_federated as _check_scope
""")
    web = _get(tree, "maybe_attach_web_record")
    pos = next(i for i, n in enumerate(web.body) if ast.unparse(n).startswith("hub ="))
    link = ast.parse("async with _web_record(record_id): pass").body[0]
    link.body, web.body[pos:] = web.body[pos:], [link]
    mount = _get(tree, "mount_plugin_and_manual")
    mount.body = [n for n in mount.body if getattr(n, "module", "") != "gsuid_core.ai_core.database.models"
                  and not (isinstance(n, ast.For) and ast.unparse(n.target) == "source")]
    # A plugin may also store unrelated notes with a world-like ref.
    prune = _get(tree, "_prune_empty_world_hubs")
    loop, = [s for s in prune.body if isinstance(s, ast.For)]
    loop.body[:0] = ast.parse("""
if hub.kind != CogKind.ENTITY.value or hub.source != "plugin" or hub.owner_user_id or hub.scope_key:
    continue
""").body
    _get(tree, "spawn_cognition_mount").body = ast.parse(
        "raise _Unsupported('background knowledge indexing requires the host lifecycle')"
    ).body
    # Private document storage has narrower visibility than the world graph.
    # Keep the native unresolved/ambiguous branches. Never publish a private
    # document, or even its title, as a world node.
    resolver = _get(tree, "_resolve_doc_hub")
    denied = "raise _Unsupported('a private document cannot be attached to the world graph')"
    resolver.body[0].body = ast.parse(denied).body
    assert "_ensure_world_hub" in ast.unparse(resolver.body[-1])
    resolver.body[-1:] = ast.parse(denied).body
    # The disabled native mount exits before any storage operation.
    block = next(n for n in _get(tree, "_run_cognition_mount_body").body if isinstance(n, ast.Try))
    block.body = [ast.With(items=ast.parse("with _private_mount(): pass").body[0].items, body=block.body)]
    rebuild = _get(tree, "rebuild_cognition_mount")
    lock, = [n for n in rebuild.body if isinstance(n, ast.AsyncWith)]
    # A single transaction can safely reset plugin mirrors only. Never
    # remove an unrelated edge, runtime article or another scope's node.
    index = next(i for i, n in enumerate(lock.body) if ast.unparse(n).startswith("stats ="))
    lock.body[:index] = ast.parse("await _reset_plugin_index()").body
    lock.body = [n for n in lock.body if "_restore_runtime_mount" not in ast.unparse(n)]
    wrapper = ast.parse("with _private_mount(): pass").body[0]
    wrapper.body = [lock]
    rebuild.body[-1] = wrapper
    _get(tree, "expand_hub").body[1:1] = ast.parse("_check_scope(scope)").body
    _emit(files, "cognition/hub", ast.unparse(ast.fix_missing_locations(tree)))
    native = ast.parse(source("cognition/__init__.py"))
    exports = [n for n in native.body if getattr(n, "module", "") == "gsuid_core.ai_core.cognition.hub"
               or isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "__all__"]
    files["plugin_ai_resources/cognition/__init__.py"] += b"\n" + ast.unparse(ast.Module(exports, [])).encode()
