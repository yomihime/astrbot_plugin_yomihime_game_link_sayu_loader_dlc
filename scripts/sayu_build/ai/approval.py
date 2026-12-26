"""Bind native approval rows and in-memory indexes to the same private owner."""

import ast

from sayu_build.ai.store import _models
from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


DIGESTS = {
    "__init__.py": "e71a8c3b956b1c297dce9573fd65bed03a89b81ef415c322f253e4d5e8d4fac2",
    "models.py": "d1779b8493241275cacf251edd4b52aefbf4bb628c52c89f3a52a6445bea26b2",
    "delivery.py": "f0aa4655b3b0d19be25c96875762a78d528dbe61c16984446c1170b3b6c4c463",
    "center.py": "8b2a30ae1b78634b01d43b6960ef1a992e5e92963d237c148abf731647422faa",
}
_INDEXES = {
    "_PENDING_OPERATORS": "pending", "_PENDING_SESSIONS": "sessions",
    "_FULL_ACCESS_USERS": "full_access", "_TOOL_GRANTS": "tools",
    "_SUBMIT_META": "metadata", "_TOOL_BODIES": "bodies",
}


class ScopeIndexes(ast.NodeTransformer):
    def visit_AnnAssign(self, node):
        if getattr(node.target, "id", None) in _INDEXES:
            return None
        return self.generic_visit(node)

    def visit_Name(self, node):
        if node.id in _INDEXES:
            return ast.parse("_scope.current()." + _INDEXES[node.id], mode="eval").body
        return node

    def visit_Try(self, node):
        self.generic_visit(node)
        # An expired grant is not a plugin callback failure.
        if any(getattr(h.type, "id", None) == "Exception" for h in node.handlers):
            node.handlers.insert(0, ast.ExceptHandler(type=ast.Name(id="_Unsupported"), body=[ast.Raise()]))
        return node


def _prepend(fn, code):
    offset = int(ast.get_docstring(fn) is not None)
    fn.body[offset:offset] = ast.parse(code).body


def _approval_models(tree):
    _models(tree, "ai-approval", "BaseIDModel")
    tree.body[:0] = ast.parse("""
from plugin_ai.approval import ApprovalScope
from gsuid_core.ai_core import check_active
_scope = ApprovalScope(check_active)
""").body
    model = next(n for n in tree.body if getattr(n, "name", "") == "AIApprovalRequest")
    add = next(n for n in model.body if getattr(n, "name", "") == "add")
    _prepend(add, "_scope.operator(kw.get('operator_user_id'), adapter=kw.get('bot_id'), write=True)")


def _approval_center(tree):
    # The catalogue, deadline, deduplication and CAS are the native operations.
    # Never claim a coded approval when the background executor cannot resume it.
    tree.body[:0] = ast.parse("from .models import _scope").body
    access = {
        "register_approval_category": "_scope.register()",
        "set_full_access_resolver": "_scope.register()",
        "set_full_access": "_scope.operator(user_id, write=True)",
        "is_full_access": "_scope.operator(user_id, ev)",
        "has_pending": "_scope.operator(user_id)",
        "grant_tool_call": "_scope.operator(user_id, write=True)",
        "consume_tool_grant": "_scope.operator(user_id, write=True)",
        "submit": (
            "_scope.submission(ev, operator_user_id, operator_user_pm, bot_id, "
            "origin_session_id or current_caller_session_id(), category, payload)"
        ),
        "log_question": "_scope.operator(event=ev, write=True)",
        "resolve": "_scope.resolver(resolver_user_id)",
        "locate": "_scope.resolver(resolver_user_id)",
        "list_pending_for_resolver": "_scope.resolver(resolver_user_id)",
        "_can_resolve": "_scope.resolver(resolver_user_id)",
        "_expire_one": "await _scope.verify_row(AIApprovalRequest, row)",
    }
    for fn in tree.body:
        if not isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef)):
            continue
        if fn.name in access:
            _prepend(fn, access[fn.name])
        if fn.name == "resolve_row":
            claim = next(i for i, stmt in enumerate(fn.body) if isinstance(stmt, ast.Assign)
                         and ast.unparse(stmt.targets[0]) == "new_status")
            fn.body[claim:claim] = ast.parse(
                "await _scope.verify_row(AIApprovalRequest, row, approved=approved)"
            ).body
            for expr in ast.walk(fn):
                if isinstance(expr, ast.Await) and ast.unparse(expr.value).startswith("cat.on_resolve("):
                    expr.value = ast.Call(func=ast.Name(id="_resume"), args=[expr.value], keywords=[])
        elif fn.name == "tool_call_gate":
            plan = next(i for i, n in enumerate(fn.body) if isinstance(n, ast.Assign)
                        and ast.unparse(n.targets[0]) == "linked_task_id")
            fn.body[plan+1:plan+1] = ast.parse("""
if linked_task_id:
    raise _Unsupported("AI planning requires an authorized executor")
""").body
        elif fn.name in ("hold_kanban_task_waiting", "_spawn_approved_followup", "_run_approved_followup"):
            fn.body = ast.parse("raise _Unsupported('approval continuation requires the host AI executor')").body
        elif fn.name == "_fail_linked_task":
            fn.body = ast.parse("""
from .delivery import _linked_task_id, teardown_suspended_capability
if rejected and session_has_pending(row.origin_session_id):
    return
if _linked_task_id(row):
    raise _Unsupported("cannot cancel a task owned by an external executor")
await teardown_suspended_capability(row, reason)
""").body


def _approval_delivery(data, declarations):
    selected = declarations(data, """from __future__ import annotations
import time, json
from typing import Optional
from gsuid_core.i18n import t
from gsuid_core.config import core_config
from gsuid_core.logger import logger
from gsuid_core.bot import _Bot
from .models import DEFAULT_APPROVAL_TTL, AIApprovalRequest, session_has_pending
""", """
_payload_str _window_phrase format_confirm_dm _pick_ws_bot _dm_user _dm_master
send_confirm_dm notify_approver notify_closed ack_direct _linked_task_id teardown_suspended_capability
""")
    tree = ast.parse(selected)
    for fn in tree.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if fn.name == "_pick_ws_bot":
            # Never choose another logged-in account as a transport.
            fn.body = [stmt for stmt in fn.body if not (
                isinstance(stmt, ast.If) and "fallback_any" in ast.unparse(stmt.test)
            )]
        elif fn.name == "teardown_suspended_capability":
            end = next(i for i, n in enumerate(fn.body) if isinstance(n, ast.ImportFrom))
            fn.body[end:] = ast.parse("raise _Unsupported('no suspended agent session in this worker')").body
    return tree


def add_approval_api(files, declarations, guarded):
    root = "plugin_ai_resources/approval/"
    files[root] = b""
    for path, digest in DIGESTS.items():
        name = "approval/" + path
        raw = verified_source(REFERENCE, "gsuid_core/ai_core/" + name, digest, commit=COMMIT)
        tree = ast.parse(raw)
        if path == "models.py":
            _approval_models(tree)
        elif path == "center.py":
            _approval_center(tree)
        elif path == "delivery.py":
            tree = _approval_delivery(raw, declarations)
        data = guarded(ast.unparse(ScopeIndexes().visit(tree)), name)
        compile(data, name, "exec")
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        files[root + path] = notice.encode() + data
