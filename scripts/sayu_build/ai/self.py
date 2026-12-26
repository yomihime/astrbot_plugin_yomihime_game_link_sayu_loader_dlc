"""Private delegation, persona tools and persistent self notes."""

import ast


DIGESTS = {
    "buildin_tools/self_info.py": "02fbd2dd306267d363dfcb408f134eda217b78d947a677a3833d20df1ba6d5ee",
    "buildin_tools/subagent.py": "ae6107f9e649e28f7899eea781f1e2f8df246314c3c067b3b1b39cdfc1b19f79",
    "self_cognition.py": "e5633196b6ded778ccb617635d363b36c5dc296b7bbe42f37399afc942046e1b",
    "cognition/distill.py": "58550e17722e2bf978a7f68ca66f84b99d4f676a2f9a5cfce73cfad421c7d002",
}


_TOOLS = """from __future__ import annotations
from typing import Literal, Optional
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from plugin_ai.cognition import check_context as _check_context
from plugin_ai.store import owner as _owner
try:
    from pydantic_ai import RunContext
except ModuleNotFoundError:
    pass
"""


def _function(tree, name):
    return next(fn for fn in tree.body if getattr(fn, "name", "") == name)


def _tool_code(tree):
    # An unavailable private operation is not an ordinary model/tool failure.
    for node in ast.walk(tree):
        if isinstance(node, ast.Try) and any(getattr(h.type, "id", "") == "Exception" for h in node.handlers):
            node.handlers.insert(0, ast.ExceptHandler(type=ast.Name("_Unsupported"), body=[ast.Raise()]))
    return ast.unparse(tree).encode()


def bind_parent_session(tree, name):
    """Bind both kinds of delegation to the current history partition."""
    method = _function(tree, name)
    method.body = [n for n in method.body if not (
        isinstance(n, ast.ImportFrom) and n.module == "gsuid_core.ai_core.session_registry"
    )]
    lookup, = (n for n in ast.walk(method) if isinstance(n, ast.Call)
               and ast.unparse(n.func) == "get_ai_session_registry().get_ai_session")
    lookup.func = ast.Name(id="_parent_session", ctx=ast.Load())
    tree.body.extend(ast.parse("from plugin_ai.conversation import parent_session as _parent_session").body)


def _subagent(data, declarations):
    tree = ast.parse(declarations(data, _TOOLS + """
import re
from gsuid_core.i18n import t as i18n_t
from gsuid_core.ai_core.control.lines import RES_HANDLE_RE
""", """
_INCOMPLETE_DELIVERY_MARKERS _ARTIFACT_REGISTERED_RE looks_like_incomplete_subagent_delivery
_caller_persona_name
create_subagent _TRANSIENT_DEFAULT_PROFILES _create_subagent_impl _dispatch_transient_capability_agent
_delivery_wake_delegate_block _maybe_fold_subagent_receipt _dispatch_via_kanban
"""))
    # No remote parent session or Kanban runner. Keep caller binding, node
    # selection, access checks, delivery guards and native transient profiles.
    impl = _function(tree, "_create_subagent_impl")
    bind_parent_session(tree, "_caller_persona_name")
    impl.body[1:1] = ast.parse("""
if _owner(optional=True) and ctx.deps.ev is not None:
    _check_context(ctx)
""").body
    # Native skips the decision memo before database startup. There is no
    # private store during plugin import or an unbound local invocation.
    entry = _function(tree, "create_subagent")
    memo = next(n for n in entry.body if isinstance(n, ast.Expr) and isinstance(n.value, ast.Await))
    entry.body[entry.body.index(memo)] = ast.If(
        test=ast.parse("_owner(optional=True) is not None", mode="eval").body, body=[memo], orelse=[]
    )
    wake = _function(tree, "_delivery_wake_delegate_block")
    wake.body = [n for n in wake.body if not isinstance(n, ast.ImportFrom)]
    wake.body[-2:] = ast.parse("raise _Unsupported('delegation wake requires a task runner')").body
    for name, reason in (
        ("_dispatch_via_kanban", "Kanban execution requires a host task runner"),
        ("_maybe_fold_subagent_receipt", "long receipts require the host artifact store"),
    ):
        fn = _function(tree, name)
        guard = next(i for i, stmt in enumerate(fn.body) if isinstance(stmt, ast.If))
        fn.body[guard + 1:] = ast.parse(f"raise _Unsupported({reason!r})").body
    return _tool_code(tree)


def _self_info(data, declarations):
    tree = ast.parse(declarations(data, _TOOLS + """
import asyncio, json
from pathlib import Path
from gsuid_core.i18n import t
from gsuid_core.ai_core.persona.persona import Persona
from gsuid_core.utils.resource_manager import RM
from plugin_ai.persona import checked
""", "read_persona_card get_self_persona_info get_self_info update_self_note query_self_episodes _read_text"))
    query = _function(tree, "query_self_episodes")
    query.body[1:1] = ast.parse("_check_context(ctx)").body
    profile = _function(tree, "get_self_info")
    # Resolve the persona against local config as for a fresh native session.
    first = next(n for n in profile.body if isinstance(n, ast.Try))
    first.body.pop(0)
    profile.body[1:1] = ast.parse("""
if _owner(optional=True) and ctx.deps.ev is not None:
    _check_context(ctx)
""").body
    update = _function(tree, "update_self_note")
    # Retain the earlier scheduled-task denial, before resolving the writer.
    index = next(i for i, stmt in enumerate(update.body) if isinstance(stmt, ast.If))
    update.body[index + 1:index + 1] = ast.parse("_check_context(ctx)").body
    for stmt in ast.walk(_function(tree, "get_self_persona_info")):
        if isinstance(stmt, ast.Assign) and isinstance(stmt.targets[0], ast.Name):
            if stmt.targets[0].id in {"config_path", "audio_path", "image_path", "avatar_path"}:
                stmt.value = ast.Call(func=ast.Name("_path"), args=[stmt.value], keywords=[])
    tree.body.extend(ast.parse("""
def _path(path):
    return checked(path) if path is not None else None
""").body)
    return _tool_code(tree)


def outbound(data, declarations):
    tree = ast.parse(declarations(data, """
import time
from datetime import datetime
from gsuid_core.i18n import t as i18n_t
from gsuid_core.logger import logger
from plugin_ai.store import owner as _owner
""", "write_decision_memo _db_ready"))
    fn = _function(tree, "write_decision_memo")
    fn.body[:0] = ast.parse("""
current = _owner(write=True)
if owner_user_id and current.actor != owner_user_id:
    raise _Unsupported("decision memo belongs to another owner")
""").body
    return ast.unparse(tree).encode()


def _preferences(tree):
    """Apply usage counters on the issuing task while its grant is still live."""
    tail = _function(tree, "load_speaker_preference_tail")
    speaker = next(n for n in tail.body if isinstance(n, ast.If) and ast.unparse(n.test) == "not speaker")
    tail.body.insert(tail.body.index(speaker) + 1, ast.parse(
        "check_scope(make_scope_key(ScopeType.USER_GLOBAL, speaker), speaker)"
    ).body[0])
    applied = next(n for n in tail.body if isinstance(n, ast.If) and ast.unparse(n.test) == "applied_ids")
    applied.body = [n for n in applied.body if not isinstance(n, (ast.Import, ast.AsyncFunctionDef))]
    applied.body[-1:] = ast.parse("await AIMemPreference.touch_applied(touch_ids)").body


def _self_memory(tree):
    query = _function(tree, "retrieve_self_episodes")
    query.body.insert(1, ast.parse("check_scope(_self_scope(bot_id or 'default', persona_name))").body[0])
    update = _function(tree, "overwrite_self_model_field")
    update.body.insert(1, ast.parse("check_scope(_self_scope(bot_id, persona_name))").body[0])
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "gsuid_core.utils.database.base_models":
            node.module = "plugin_ai.identity"
            node.names = [ast.alias(name="identity_session", asname="async_maker")]
    _preferences(tree)


def build(name, data, declarations):
    if name == "buildin_tools/subagent.py":
        return _subagent(data, declarations)
    if name == "buildin_tools/self_info.py":
        return _self_info(data, declarations)
    if name == "cognition/distill.py":
        return data
    if name == "self_cognition.py":
        tree = ast.parse(declarations(data, """from __future__ import annotations
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence
from gsuid_core.logger import logger
from gsuid_core.i18n import t as i18n_t
from .memory.scope import ScopeType, make_scope_key, self_scope_key, self_scope_read_keys
from .memory.retrieval.event_time import preference_written_on, one_off_schedule_expired, looks_like_one_off_relative_schedule
from plugin_ai.cognition import check_scope
""", """
_SELF_MODEL_KEY _MAX_ITEMS_PER_FIELD _MAX_NOTE_CHARS _FIELDS _ONTOLOGY_FIELD
_normalize_self_model _self_model_state _self_scope get_self_model add_self_note
overwrite_self_model_field retrieve_self_episodes
_PINNED_SPEAKER_RE _PAREN_SPEAKER_ID_RE _USER_MENTION_RE _STANDING_PREF_CONTEXTS
_QUOTE_ANNOT_RE _MAX_GENERAL_PREFS _MAX_DOMAIN_PREFS _pref_tier _strip_quote_annotation
note_applies_to_speaker collect_speaker_preference_rules render_speaker_preference_tail load_speaker_preference_tail
default_self_ontology ensure_self_ontology
_NEG_MARKERS _has_negation_marker _rule_subsumed _SELF_MODEL_BLOCK_MAX_CHARS
_SELF_MODEL_ITEM_DISPLAY_MAX _SELF_MODEL_INJECT_ITEMS_MAX _dedup_recent_notes
_compute_live_recurring_topics build_self_cognition_context build_relationship_context
"""))
        _self_memory(tree)
        context = _function(tree, "build_self_cognition_context")
        context.body.insert(int(ast.get_docstring(context) is not None), ast.parse("check_scope(scope_key)").body[0])
        note = _function(tree, "add_self_note")
        for key in ("get_self_model", "ensure_self_ontology"):
            _function(tree, key).body[1:1] = ast.parse("check_scope(_self_scope(bot_id, persona_name))").body
        index = next(i for i, n in enumerate(note.body) if isinstance(n, ast.Expr) and isinstance(n.value, ast.Await))
        note.body[index:index] = ast.parse("""
check_scope(target_state_scope, owner_uid)
check_scope(resolved_scope or _self_scope(bot_id, persona_name), owner_uid)
""").body
        return _tool_code(tree)
    raise ValueError(name)
