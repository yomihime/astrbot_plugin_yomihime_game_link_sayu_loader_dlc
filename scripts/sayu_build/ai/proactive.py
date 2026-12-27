"""Assemble local DM, history and output policy without a second delivery system."""

import ast

from sayu_build.ai.conversation import _private_tables, _scope_methods
from sayu_build.ai.session import session_logger
from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


DIGESTS = {
    "session_logger.py": "33e2de39c1cb69d21283be4978073b4576391ef37c52d12e2281e0a0b1012e79",
    "context_assembly.py": "d8eaee4d17d19abee31f2b1b93cbb5dab0767bb6ff10d7995c2211e94d29c983",
    "ai_router.py": "cf89347ec943d31d73bb015eab2bdd13edc329dfa1a3303e32a30827e6c73d54",
    "persona/group_context.py": "e78acff19622d69a45c7870e4a422b0f5a275ed43b8a0a020e1502f5e9d35a46",
    "persona/self_repetition.py": "7b68c7ee907b7a63fa65491f522e4a141cd2da0232a097c68ac1b276d611eb99",
    "persona/homeostasis.py": "c5e9867536779fb4bdc64762bb6ea36b31567759f30482bd09f702308656c26d",
    "persona/presence.py": "ef242e86f9fba8a856782087be08122c373bf524df20e2e4accd0076518bb7d5",
    "autonomy/delivery.py": "0567d6572d5b1b1ffdd5d5d03d5ac4e22bae8258d334c5c38821661344a35c0f",
    "autonomy/select.py": "02f8496080c2ef8794182246c25db82a7955c7b2f04c60eab80767176c823b82",
    "autonomy/models.py": "314b4d0d53675801dcb4af62194c72739a6f94444c3546aa413e64a0ac6c7f3a",
    "autonomy/micro_arc.py": "142514c8590423477f336894c4f751c56d599fd7e8d9e446021efc88ae499c67",
    "heartbeat/__init__.py": "c37eed1e83405cd10763f30c004aa9a9dd0926816f2935d472bd7dc145a2ca10",
    "heartbeat/inspector.py": "b1d329d533e953ecfa2300e1b4800d5afc20f5441d64645fccbb7896a4c32312",
    "heartbeat/decision.py": "f9799be3777efbf42ceb594611a9fa7d74baf3294ef6bf1c9e6030365504aaca",
    "proactive/__init__.py": "38db1b695423e12585604d8888c90666d1b2c330da2b8bb3c93f5c28b45bcc79",
    "proactive/policy.py": "9006b05a21a4b8b7a7aa48e317602f29a16f003a99d59d7d7994700353555e09",
    "proactive/dispatcher.py": "7a37cec9e1112d998119a77b5dc9b6f753bb22dfc4fb933b4b27ccd70e96e79d",
    "proactive/dm_lease.py": "66c94f7cfa94f78fe4bdf2ca10e9a9ac3dfd70006c679f4bee72b40dfe5b9bb0",
    "proactive/speak.py": "79df10607306b9ec23087cbbd19018f2e0f56d8c5274e716f115eb1a0749f413",
    "proactive/emitter.py": "fd24128746af98eaf7947527e6150bef7c446b45d65eb00cf48bcaff4529e0d5",
    "proactive/_scope.py": "48c3e49bf713b06f292b466605b710e1e7a663e4fa13a77fcc9dd5fffee64a04",
}


def _prepend(fn, code):
    index = int(ast.get_docstring(fn) is not None)
    fn.body[index:index] = ast.parse(code).body


def _dm(data):
    tree = ast.parse(data)
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef):
            continue
        if fn.name == "_path":
            fn.body = ast.parse("return _lease_file(AI_CORE_PATH)").body
        elif fn.name == "_load_locked":
            # The native error path reuses the last known cache. Don't lend
            # a previous caller's preferences after failing to stat a new path.
            for node in ast.walk(fn):
                if isinstance(node, ast.ExceptHandler) and getattr(node.type, "id", "") == "OSError":
                    node.body[:0] = ast.parse("if path != _cached_path:\n    raise").body
        elif fn.name == "_save_locked":
            for node in fn.body:
                if isinstance(node, ast.Assign) and ast.unparse(node.value) == "_path()":
                    node.value = ast.parse("_lease_file(AI_CORE_PATH, write=True)", mode="eval").body
        elif not fn.name.startswith("_"):
            _prepend(fn, f"_identity(user_id, bot_id, write={fn.name != 'get_active_dm_lease'})")
    tree.body.extend(ast.parse(
        "from plugin_ai.proactive import lease_file as _lease_file, require_identity as _identity"
    ).body)
    return ast.unparse(tree).encode()


def _dispatcher(data):
    tree = ast.parse(data)
    for node in list(tree.body):
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "_dispatcher":
            tree.body.remove(node)
        elif getattr(node, "name", "") == "get_dispatcher":
            node.body = ast.parse("return _service(UnifiedProactiveDispatcher)").body
        elif getattr(node, "name", "") == "UnifiedProactiveDispatcher":
            _scope_methods(node)
    tree.body.extend(ast.parse(
        "from plugin_ai.conversation import current as _current, service as _service"
    ).body)
    return ast.unparse(ast.fix_missing_locations(tree)).encode()


def _emitter(data):
    tree = ast.parse(data)
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "emit_proactive_message":
            # Native early exits (silence, throttling, no transport) need no
            # grant. Validate before persona, history or delivery side effects.
            index = next(i for i, item in enumerate(node.body)
                         if isinstance(item, ast.AnnAssign) and ast.unparse(item.target) == "extra_metadata")
            node.body[index:index] = ast.parse("""
from plugin_ai.proactive import check_session_target
check_session_target(event)
if generator_log_files and any(Path(p).name != p for p in generator_log_files):
    raise _Unsupported("session log references must use local filenames")
""").body
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            if ast.unparse(node.value.func) == "_asyncio.create_task":
                # Settle the current owner's journal before releasing its grant.
                node.value = ast.Await(node.value.args[0])
        if isinstance(node, ast.Try):
            node.handlers.insert(0, ast.ExceptHandler(ast.Name(id="_Unsupported"), body=[ast.Raise()]))
    return ast.unparse(ast.fix_missing_locations(tree)).encode()


def _assembly(data, declarations):
    data = declarations(data, """from __future__ import annotations
import time
from typing import Dict, List, Optional, Tuple
from gsuid_core.bot import Bot
from gsuid_core.ai_core.kits.base import join_named_blocks
from gsuid_core.ai_core.relationship import RelationshipView
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Event
from plugin_ai.proactive import context_blocks as _blocks, check_session_target as _target
from plugin_ai.proactive import check_dynamic_target as _dynamic
""", """_load_stable_journal_block build_stable_context fire_stable_context_hooks turn_allows_full_context
history_line_is_assistant _ALWAYS_SUFFIX_BLOCKS _ADDRESSED_FULL_BLOCKS _SUFFIX_EXEMPT_BLOCKS suffix_allowed_blocks
assemble_dynamic_context _populate_tail_blocks _ensure_kernel_blocks _SUFFIX_PRODUCT_CAP
_CAP_EXEMPT_BLOCKS _SUFFIX_KEEP_ORDER _cap_group_suffix_blocks _apply_suffix_block_policy
master_title_turn_hint _inject_master_title_hint build_session_system_prompt_with_meta build_session_system_prompt""")
    tree = ast.parse(data)
    for fn in tree.body:
        if isinstance(fn, ast.FunctionDef) and fn.name == "master_title_turn_hint":
            _prepend(fn, "if ctx.ev is not None: _target(ctx.ev)")
        if isinstance(fn, ast.AsyncFunctionDef):
            if fn.name == "assemble_dynamic_context":
                _prepend(fn, "_dynamic(user_id, bot_id, group_id, event, hook_ctx, bot)")
            elif fn.name == "_populate_tail_blocks":
                _prepend(fn, "_dynamic(user_id, bot_id, group_id, event, ctx)")
            else:
                _prepend(fn, "_target(event)")
            for node in ast.walk(fn):
                if isinstance(node, ast.Call) and ast.unparse(node.func) == "asyncio.gather":
                    node.func = ast.Name(id="_blocks")
                if isinstance(node, ast.ImportFrom) and node.module == "gsuid_core.pool":
                    node.module = "gsuid_core.ai_core.journal.storage"
    return ast.unparse(ast.fix_missing_locations(tree)).encode()


def _router(data, declarations):
    data = declarations(data, """from __future__ import annotations
import time
from typing import Optional
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.message_history import get_history_manager
from gsuid_core.models import Event
from .configs.task_kinds import TASK_CHAT
from .context_assembly import build_session_system_prompt_with_meta
from .persona import persona_config_manager
from .gs_agent import GsCoreAIAgent, create_agent
from .session_registry import get_ai_session_registry
from plugin_ai.persona import directory as _directory, persona_files as _files
from plugin_ai.proactive import check_session_target as _target
""", """_STABLE_PROMPT_TTL _get_persona_mtime _maybe_refresh_stable_prompt
_check_persona_changed _get_or_create_ai_session get_ai_session""")
    tree = ast.parse(data)
    for fn in tree.body:
        if getattr(fn, "name", "") == "_get_or_create_ai_session":
            _prepend(fn, "_target(event, session_id)")
        elif getattr(fn, "name", "") == "_get_persona_mtime":
            for node in fn.body:
                if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "persona_dir":
                    node.value = ast.parse("_directory(persona_name)", mode="eval").body
                if isinstance(node, ast.For):
                    node.iter = ast.parse("_files(persona_dir)", mode="eval").body
    return ast.unparse(tree).encode()


def _heartbeat(data):
    tree = ast.parse(data)
    for node in ast.walk(tree):
        if isinstance(node, ast.Try) and any(getattr(h.type, "id", "") == "Exception" for h in node.handlers):
            node.handlers.insert(0, ast.ExceptHandler(ast.Name(id="_Unsupported"), body=[ast.Raise()]))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "run_heartbeat":
                _prepend(node, """
if history and persona_name:
    from plugin_ai.proactive import check_session_target
    check_session_target(event)
""")
            elif node.name in ("start_for_persona", "stop_for_persona", "start_all", "stop", "is_running"):
                _prepend(node, "_check_active()")
            if node.name == "start_for_persona":
                # A module's permission to schedule its own jobs never
                # authorizes enumerating other callers' private histories.
                setup = next(item for item in node.body if isinstance(item, ast.Try))
                index = next(i for i, item in enumerate(setup.body)
                             if isinstance(item, ast.Expr) and ast.unparse(item.value).startswith("scheduler.add_job("))
                setup.body[index:] = ast.parse(
                    'raise _Unsupported("heartbeat inspections require a cross-session history grant")'
                ).body
    return ast.unparse(ast.fix_missing_locations(tree)).encode()


def add_proactive_api(files, declarations, guarded):
    for name, digest in DIGESTS.items():
        path = "gsuid_core/ai_core/" + name
        if name == "proactive/_scope.py":
            path = "gsuid_core/buildin_plugins/core_command/core_ai_control/state.py"
        data = verified_source(REFERENCE, path, digest, commit=COMMIT)
        if name == "session_logger.py":
            data = session_logger(data)
        elif name == "proactive/_scope.py":
            data = _private_tables(data, {"_AI_BAN_UNTIL"})
        elif name == "proactive/policy.py":
            data = data.replace(b"gsuid_core.buildin_plugins.core_command.core_ai_control.state", b"._scope")
        elif name == "proactive/dm_lease.py":
            data = _dm(data)
        elif name == "proactive/dispatcher.py":
            data = _dispatcher(data)
        elif name == "proactive/emitter.py":
            data = _emitter(data)
        elif name in ("heartbeat/inspector.py", "heartbeat/decision.py"):
            data = _heartbeat(data)
        elif name == "autonomy/delivery.py":
            tree = ast.parse(data)
            for fn in tree.body:
                if getattr(fn, "name", None) in ("peek_autonomy_merge", "ack_autonomy_merge"):
                    _prepend(fn, "_target(event)")
            tree.body.extend(ast.parse("from plugin_ai.proactive import check_session_target as _target").body)
            data = ast.unparse(tree).encode()
        elif name == "ai_router.py":
            data = _router(data, declarations)
        elif name == "context_assembly.py":
            data = _assembly(data, declarations)
        elif name == "persona/group_context.py":
            data = _private_tables(data, {"_group_context_cache"})
        code = guarded(data, name)
        compile(code, name, "exec")
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        files["plugin_ai_resources/" + name] = notice.encode() + code
