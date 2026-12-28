"""Translate the native outbound pipeline at its storage, rendering and transport boundaries."""

import ast

from sayu_build.ai.media import CSS, PRESENT, _function, _guard, _source, _until
from sayu_build.reference import COMMIT


RECEIPT = "32d82c45e1d72b60afbbd27377fc5e22229ef22cd27f1e4dbdf4cd6effaad0ad"


def _insert(fn, code, before=None):
    index = len(_until(fn, before)) if before else int(ast.get_docstring(fn) is not None)
    fn.body[index:index] = ast.parse(code).body


def _replace_body(tree, name, code):
    fn = _function(tree, name)
    fn.body[int(ast.get_docstring(fn) is not None):] = ast.parse(code).body


def delivery(data):
    tree = ast.parse(data)
    # Account for the native absence of a session when a plain command has
    # no AI storage partition. Do not look up a different actor's session.
    _insert(_function(tree, "_outbound_auditor"), """
from plugin_orm import _runtime
if _runtime.history.partition(allow_unbound=True) is None:
    return None
""", "from gsuid_core.ai_core.session_registry")
    fn = _function(tree, "send_chat_result")
    _insert(fn, """
from plugin_ai.content import check_delivery, check_prefix
check_delivery(bot, ev, at_user_id)
check_prefix(bot.ev, _reply_prefix, _reply_target)
""", "from gsuid_core.ai_core.inbox.receipt")
    _insert(fn, """
from plugin_ai.content import check_mentions
check_mentions(bot.ev, text)
""", "meme_matches =")
    _insert(_function(tree, "_send_reply_plan_groups"), """
from plugin_ai.content import check_delivery
check_delivery(bot, ev, None, turn=turn)
""")
    # Reading a meme by its filename requires a managed media library. Even
    # a plugin-supplied preselection must not become an arbitrary file read.
    _replace_body(tree, "_prepare_meme_payload",
                  "raise _Unsupported('meme selection requires an authorized media library')")
    return _guard(tree).encode()


def _presentation():
    tree = ast.parse(_source("ai_core/delivery_present.py", PRESENT))
    tree.body = [n for n in tree.body if getattr(n, "module", "") != "json_repair"]
    _replace_body(tree, "_read_image_artifact_bytes", """
from plugin_ai.planning import checked_payload
path = checked_payload(payload_path)
if not path.exists():
    return None
if path.stat().st_size > 16 * 1024 * 1024:
    raise _Unsupported('image artifact exceeds the private reply limit')
return path.read_bytes()
""")
    # Keep the library optional for non-JSON input. Invalid JSON still
    # requires the original repair algorithm.
    repair = _function(tree, "_parse_json_dict")
    handler, = (h for h in ast.walk(repair) if isinstance(h, ast.ExceptHandler)
                and "repair_json(" in ast.unparse(h))
    handler.body[:0] = ast.parse("""
try:
    from json_repair import repair_json
except ImportError as error:
    raise _Unsupported('repairing a report requires json_repair') from error
""").body

    # Markdown CSS is an embedded, digest-checked resource, not a path
    # inside a zip. Reuse the local renderer with outbound fetches disabled.
    css = _source("utils/html_render/markdown_dark.css", CSS).replace("\r\n", "\n")
    tree.body.remove(_function(tree, "_markdown_dark_css_path"))
    tree.body.extend(ast.parse(f"from plugin_ai.media import render_markdown\n_MD_CSS = {css!r}").body)
    for name in ("_send_report_images", "_try_render_markdown_image"):
        fn = _function(tree, name)
        _insert(fn, f"""
from plugin_ai.content import check_delivery
check_delivery(bot, {'ev' if name == '_send_report_images' else 'None'}, None)
""")
        fn.body = [n for n in fn.body if getattr(n, "module", "") != "gsuid_core.utils.html_render"]
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "css_path":
                node.value = ast.Name("_MD_CSS")
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "render_md_to_bytes":
                node.func = ast.Name("render_markdown")
                next(k for k in node.keywords if k.arg == "css_path").arg = "css"

    leaked = _function(tree, "_resolve_and_deliver_leaked_handles")
    _insert(leaked, """
if bot is not None:
    from plugin_ai.content import check_delivery
    check_delivery(bot, ev, None)
""")
    # The worker has a private artifact store, not an autonomous delivery
    # queue. Reject a queue-owned image before reserving or sending it.
    for node in ast.walk(leaked):
        if isinstance(node, ast.If) and ast.unparse(node.test) == "h.startswith('res_')":
            node.body = [n for n in node.body if getattr(n, "module", "") !=
                         "gsuid_core.ai_core.planning.kanban_executor"]
        if isinstance(node, ast.If) and ast.unparse(node.test).startswith("art.payload_path and "):
            node.body = [n for n in node.body if not (
                isinstance(n, ast.If) and ast.unparse(n.test) == "looked.root_task_id"
            )]
            node.body[:0] = ast.parse("""
if looked.root_task_id:
    raise _Unsupported('queued artifact delivery requires a host claim')
""").body
        if isinstance(node, ast.ExceptHandler) and ast.unparse(node.type) == "Exception":
            # A transport error must not be reported as a completed send.
            if any(isinstance(s, ast.Continue) for s in node.body):
                node.body[-1] = ast.Raise()
            else:
                node.body.append(ast.Raise())
    return _guard(tree).encode()


def add_delivery_api(files):
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
    for name, code in (
        ("delivery_present.py", _presentation()),
        ("inbox/receipt.py", _guard(ast.parse(_source("ai_core/inbox/receipt.py", RECEIPT))).encode()),
    ):
        compile(code, name, "exec")
        files["plugin_ai_resources/" + name] = notice.encode() + code
