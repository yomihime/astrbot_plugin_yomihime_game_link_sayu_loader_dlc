"""Bind the native per-turn helpers to private budgets, receipts and replies."""

import ast

from sayu_build.reference import COMMIT
from sayu_build.ai.agent import _message_helpers
from sayu_build.ai.media import _function, _guard, _until
from sayu_build.ai.planning import _source


def _pipeline(tree):
    # No master DM route exists in a plugin command. Never copy its diagnostic
    # payload to the caller. Empty masters is the native no-op case.
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "gsuid_core.ai_core.agent_errors":
            node.names = [a for a in node.names if not a.name.startswith("notify_master_")]
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Await):
            if ast.unparse(node.value.value.func).startswith("notify_master_"):
                node.value = ast.parse("_require_no_master_route()", mode="eval").body
    tree.body.extend(ast.parse("""
def _require_no_master_route():
    from gsuid_core.config import core_config
    if core_config.get_config("masters"):
        raise _Unsupported("master notifications require a host route")
""").body)
    _function(tree, "evaluate_budget").body[1:1] = ast.parse("""
from target_transport import current_reply
route = current_reply()
if route is not None and not route.matches(event):
    raise _Unsupported("budget check belongs to another command")
""").body
    budget = _function(tree, "check_budget_gate")
    blocked = next(n for n in budget.body if isinstance(n, ast.If) and ast.unparse(n.test) == "bot is not None")
    blocked.body[:0] = ast.parse("""
from plugin_ai.content import check_delivery
check_delivery(bot, event, None)
""").body
    delivery = _function(tree, "deliver_run_result")
    offset = len(_until(delivery, "if is_error:"))
    delivery.body[offset:offset] = ast.parse("""
from plugin_ai.content import check_delivery
check_delivery(bot, event, None)
""").body
    summary = _function(tree, "apply_summary_guard")
    summary.body = _until(summary, "from gsuid_core.ai_core.buildin_tools.subagent") + ast.parse(
        "raise _Unsupported('long input summarization requires an authorized model')"
    ).body
    # Only the history functions need real PydanticAI message classes.
    tree.body = [n for n in tree.body if getattr(n, "module", "") != "pydantic_ai.messages"]
    for name in ("recent_report_titles", "prev_turn_used_tools"):
        fn = _function(tree, name)
        fn.body[1:1] = ast.parse("""
from importlib.util import find_spec
if find_spec("pydantic_ai") is None:
    raise _Unsupported("message history requires PydanticAI")
""").body
    return tree


def _support():
    tree = ast.parse(_message_helpers(_source("agent_run/support.py")))
    for node in tree.body[:]:
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) in ("UserPromptContent", "UserTurnText"):
            tree.body[tree.body.index(node)] = ast.If(test=ast.Name("_has_messages"), body=[node], orelse=[])
        if getattr(node, "module", "") == "gsuid_core.ai_core.rag.tools":
            tree.body.remove(node)
            _function(tree, "_matched_delegation_only_profile").body.insert(1, node)
    sender = _function(tree, "deliver_and_record_main_text")
    offset = len(_until(sender, "send_fn ="))
    sender.body[offset:offset] = ast.parse("""
if sender is not None:
    from plugin_ai.content import check_delivery, check_mentions
    check_delivery(bot, target_ev, at_user_id)
    check_mentions(bot.ev, text)
""").body
    return tree


def _guards():
    tree = ast.parse(_message_helpers(_source("agent_run/guards.py")))
    for cls in (_function(tree, "DeliveryGuard"), _function(tree, "ToolCircuitBreaker")):
        for method in cls.body:
            if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                method.body.insert(int(ast.get_docstring(method) is not None), ast.parse("_check_active()").body[0])
    gated = _function(_function(tree, "DeliveryGuard"), "process_gated_text_part")
    visible = next(n for n in gated.body if isinstance(n, ast.If))
    offset = len(_until(visible, "if await try_send_gated"))
    visible.body[offset:offset] = ast.parse("""
from plugin_ai.content import check_delivery, check_mentions
check_delivery(st.bot, st.ev, at)
check_mentions(st.bot.ev, text)
""").body
    returns = _function(_function(tree, "ToolCircuitBreaker"), "process_tool_returns")
    returns.body[2:2] = ast.parse("""
if st.ev is not None and session_id and session_id != st.ev.session_id:
    raise _Unsupported("tool return belongs to another session")
if not st.run_extra.get("skip_observe") and st.ev is not None:
    from plugin_ai.tool_output import check_event
    check_event(st.ev)
""").body
    return tree


def add_turn_api(files, pipeline):
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
    for name, tree in (("turn_pipeline.py", _pipeline(pipeline)),
                       ("agent_run/support.py", _support()), ("agent_run/guards.py", _guards())):
        # A refused delivery or storage grant must not become a transient
        # database failure, an omitted fold or a successful fallback.
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and getattr(node.type, "id", "") == "Exception":
                node.body[:0] = ast.parse(f"""
from plugin_logger import _is_denial
if _is_denial({node.name}):
    raise
""").body
        body = _guard(tree)
        compile(body, name, "exec")
        files["plugin_ai_resources/" + name] = (notice + body).encode()
