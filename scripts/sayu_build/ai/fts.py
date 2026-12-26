"""Ship the pinned FTS5 implementation with private planning storage and sessions."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


PATH = "planning/outputs_fts.py"
DIGEST = "57161e1bec870c1150270bc789fd8fa4fd9fadbe633028bf7b5897a7a781bb11"


def _get(tree, name):
    return next(n for n in tree.body if getattr(n, "name", "") == name)


def _store(cls):
    readers = {"is_fts_available", "status", "db_path", "list_meta_state", "get_zombie_count", "search", "close"}
    for fn in cls.body:
        if isinstance(fn, ast.FunctionDef) and not fn.name.startswith("_"):
            fn.decorator_list.append(ast.parse(
                f"_private.scoped(_check_active, write={fn.name not in readers})", mode="eval"
            ).body)
    _get(cls, "__init__").body[:0] = ast.parse("""
_check_active()
self._partition = _key()
db_path = _private.checked_path(db_path)
""").body
    connect = _get(cls, "_connect")
    connect.body[:2] = ast.parse("""
_check_active()
conn = _private.connect(self._db_path, read_only)
""").body
    # A read-only command must never trigger file creation, schema changes,
    # recovery, WAL initialization or a reset through ensure_initialized().
    _get(cls, "search").body = [
        ast.parse("if _can_write(_owner()): self.ensure_initialized()").body[0]
        if ast.unparse(n) == "self.ensure_initialized()" else n for n in _get(cls, "search").body
    ]
    _get(cls, "_ensure_write_conn_locked").body[:0] = ast.parse("""
_check_active()
_private.checked_path(self._db_path)
if not _can_write(_owner()):
    self._write_conn = self._connect(read_only=True)
    return self._write_conn
""").body
    _get(cls, "_reset_corrupt_files").body[:0] = ast.parse("""
_check_active()
_owner(write=True)
_private.checked_path(self._db_path)
""").body
    _get(cls, "upsert_batch").body[:0] = ast.parse("""
entries = tuple(entries)
for entry in entries:
    _private.check_entry(entry.owner_user_id)
""").body
    _get(cls, "search").body[:0] = ast.parse("_private.check_entry(owner_user_id)").body


class _OwnerTask(ast.NodeTransformer):
    """The owner grant cannot leave this task, including during reconciliation."""

    def visit_Await(self, node):
        call = node.value
        if isinstance(call, ast.Call) and ast.unparse(call.func) == "asyncio.to_thread":
            return ast.Call(call.args[0], call.args[1:], call.keywords)
        return node

    def visit_ImportFrom(self, node):
        if node.module != "gsuid_core.utils.database.base_models":
            return node

    def visit_If(self, node):
        if ast.unparse(node.test) != "async_maker is None":
            return self.generic_visit(node)

    def visit_AsyncWith(self, node):
        # Native counts share a session. The two tables here have distinct
        # owner databases, so open each scan against its own authorized model.
        blocks = []
        for stmt in node.body:
            output = any(isinstance(n, ast.Name) and n.id == "AIToolOutputRecord" for n in ast.walk(stmt))
            # The SQLite authorizer needs an attributed column read. Both
            # planning tables use a non-null primary key.
            for call in ast.walk(stmt):
                if isinstance(call, ast.Call) and ast.unparse(call) == "func.count()":
                    model = "AIToolOutputRecord" if output else "AIAgentArtifact"
                    call.args = [ast.parse(f"col({model}.id)", mode="eval").body]
            session = ("_session(AIToolOutputRecord, partition='ai-output')" if output else
                       "_session(AIAgentArtifact, partition='ai-planning')")
            block = ast.parse(f"async with {session} as session: pass").body[0]
            block.body = [self.visit(stmt)]
            blocks.append(block)
        return blocks

    def visit_Try(self, node):
        node = self.generic_visit(node)
        if any(isinstance(handler.type, ast.Name) and handler.type.id == "Exception" for handler in node.handlers):
            node.handlers.insert(0, ast.ExceptHandler(ast.Name("_Unsupported"), None, [ast.Raise()]))
        return node


def add_fts_api(files, declarations, guarded):
    raw = verified_source(REFERENCE, "gsuid_core/ai_core/" + PATH, DIGEST, commit=COMMIT)
    tree = ast.parse(raw)
    # The host backup registry and background jobs are not private resources.
    tree.body = [n for n in tree.body if not (
        isinstance(n, ast.ImportFrom) and n.module.startswith("gsuid_core.") and
        n.module not in {"gsuid_core.logger", "gsuid_core.i18n"}
        or isinstance(n, ast.AnnAssign) and n.target.id in {"OUTPUTS_FTS_DB_PATH", "_DEFAULT_STORE",
                                                          "_RECONCILE_TASK", "_PENDING_SYNC_TASKS"}
        or isinstance(n, ast.Assign) and n.targets[0].id in {"_STORAGE_INIT_LOCK", "_STORAGE_INITIALIZED",
                                                             "_LIVE_SQLITE_NAME"}
        or getattr(n, "name", "") == "_track_sync_task"
    )]
    tree.body[2:2] = ast.parse("""
from plugin_ai import fts as _private
from plugin_ai.planning import checked_payload as _payload, partition_key as _key
from plugin_ai.store import owner as _owner, can_write as _can_write, state_session as _session
""").body
    tree.body.extend(ast.parse("""
_store = _private.store_cache(OutputsFtsStore, _check_active)

def __getattr__(name):
    if name == "OUTPUTS_FTS_DB_PATH":
        _check_active()
        return _private.database_path()
    raise AttributeError(name)
""").body)
    _store(_get(tree, "OutputsFtsStore"))
    read = _get(tree, "read_safe_payload_text")
    check = next(i for i, n in enumerate(read.body) if isinstance(n, ast.Try))
    read.body[check] = ast.parse("safe_path = _payload(payload_path)").body[0]
    for kind in ("artifact", "tool_output"):
        build = _get(tree, f"build_{kind}_entry")
        user = "owner_user_id" if kind == "tool_output" else "None"
        build.body[:0] = ast.parse(f"_private.check_entry({user}, payload_path)").body
        _get(tree, f"schedule_{kind}_upsert").body = ast.parse(f"""
if snapshots:
    _build_and_upsert_{kind}s_sync(get_outputs_fts_store(), tuple(snapshots))
""").body
    _get(tree, "get_outputs_fts_store").body = ast.parse("return _store()").body
    _get(tree, "init_outputs_fts_storage").body = ast.parse("get_outputs_fts_store().ensure_initialized()").body
    _get(tree, "shutdown_outputs_fts").body = ast.parse("""
store = _store(remove=True)
if store is not None:
    store.close()
""").body
    for name in ("register_outputs_backup_hints", "spawn_outputs_fts_reconcile"):
        _get(tree, name).body = ast.parse("raise _Unsupported('host backup and detached FTS jobs unavailable')").body
    for fn in tree.body:
        if isinstance(fn, ast.AsyncFunctionDef):
            _OwnerTask().visit(fn)
            if any(arg.arg == "store" for arg in fn.args.kwonlyargs):
                write = fn.name != "search_outputs_fts"
                offset = int(ast.get_docstring(fn) is not None)
                fn.body[offset:offset] = ast.parse(f"""
_check_active()
_owner(write={write})
if store is not None and (type(store) is not OutputsFtsStore or store._partition != _key()):
    raise _Unsupported("invalid private output index")
""").body
    body = guarded(ast.unparse(tree).encode(), PATH)
    compile(body, PATH, "exec")
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
    files["plugin_ai_resources/" + PATH] = notice.encode() + body
