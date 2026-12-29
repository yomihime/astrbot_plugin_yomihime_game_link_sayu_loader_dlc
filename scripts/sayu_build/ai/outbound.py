"""Project native quote resolution and delivery bookkeeping onto private AI tables."""

import ast

from sayu_build.ai import declarations
from sayu_build.ai.store import _models
from sayu_build.syntax import definition


DIGESTS = {
    "database/outbound.py": "f3bedcd60335a1c57eaa357b6a0de423118a06e0021c4d25ecfda0d75df30708",
    "memory/retrieval/relevance.py": "bc3c58c5f570a72287090386070a9fcb58d2d878c605af0f202f6d397263af5a",
}


def activity(tree, code):
    first = next(i for i, n in enumerate(code) if getattr(n, "name", "") == "AIAutonomyActivity")
    tree.body.extend(ast.parse("from plugin_ai.outbound import check_activity_adapter as _check_adapter").body)
    tree.body.extend(code[first:])
    model = definition(tree, "AIAutonomyActivity", recursive=True)
    definition(model, "insert_activity", recursive=True).body[:0] = ast.parse("_check_adapter(bot_id)").body
    restore = definition(model, "restore_rows", recursive=True)
    restore.body[1:1] = ast.parse("for row in rows: _check_adapter(row.bot_id)").body
    _models(tree, "ai-activity", "BaseIDModel", private_name="_PrivateActivity")


def ledger(tree):
    tree.body = [n for n in tree.body if not (isinstance(n, ast.Import)
                 and n.names[0].asname == "_base_models")]
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "gsuid_core.utils.database.base_models":
            node.names = [n for n in node.names if n.name != "sqlite_gated_write"]
    _models(tree, "ai-outbound", "BaseIDModel")
    tree.body.extend(ast.parse("""
from plugin_ai.store import state_session as _session
from plugin_ai.outbound import check_audit_owner as _check_owner
""").body)
    definition(tree, "record", recursive=True).body[:0] = ast.parse("_check_owner(owner_user_id)").body
    # The private session already holds the write gate. Retain the native
    # unique key, conflict rollback and re-read in one transaction.
    claim = definition(tree, "check_and_claim", recursive=True)
    block, = [n for n in claim.body if isinstance(n, ast.AsyncWith)]
    block.items[0].context_expr = ast.parse(
        "_session(cls, partition='ai-outbound', write=True)", mode="eval"
    ).body
    gate, = [n for n in block.body if isinstance(n, ast.AsyncWith)]
    assert "sqlite_gated_write" in ast.unparse(gate.items[0].context_expr)
    index = block.body.index(gate)
    block.body[index:index + 1] = gate.body
    start = next(i for i, n in enumerate(claim.body) if isinstance(n, ast.Assign)
                 and getattr(n.targets[0], "id", "") == "maker")
    claim.body[start:] = [block]
    claim.body[1:1] = ast.parse("_check_active()").body


def relevance(tree):
    # ASCII tokenization does not use the optional jieba dictionary.
    method = definition(tree, "extract_query_content_tokens", recursive=True)
    imp, = [n for n in method.body if isinstance(n, ast.Import) and n.names[0].name == "jieba"]
    method.body[method.body.index(imp)] = ast.parse("jieba = _segmenter").body[0]
    tree.body.extend(ast.parse("""
from plugin_ai.outbound import Segmenter as _Segmenter
_segmenter = _Segmenter(_check_active)
""").body)


def outbound(data):
    tree = ast.parse(declarations(data, """from typing import Optional, Sequence, NamedTuple
from plugin_ai.outbound import check_event as _check_event, event_database as _event_database
""", """
_OUTBOUND_TOPIC_N QuoteResolve _fmt_hm _quote_resolve_from_audit_hit inspect_quote_relation resolve_quote record_outbound
ImageClaim ResOwner lookup_res_owner speaker_may_take_res res_owner_refusal try_claim_image_delivery
release_image_delivery lookup_group_delivery_hit resolve_artifact_semantic_topic ensure_outbound_topic_from_artifact
"""))
    for name in ("inspect_quote_relation", "resolve_quote"):
        method = definition(tree, name, recursive=True)
        # Supplied records are local data. Validate identity only for the
        # path that consults a live delivery's history manager.
        for branch in ast.walk(method):
            if isinstance(branch, ast.If):
                for index, item in enumerate(branch.body):
                    if isinstance(item, ast.Assign) and "find_by_msg_id" in ast.unparse(item.value):
                        branch.body[index:index] = ast.parse("_check_event(ev)").body
                        break
    writes = {"record_outbound", "try_claim_image_delivery", "release_image_delivery"}
    for name in (*sorted(writes), "lookup_group_delivery_hit", "resolve_quote"):
        method = definition(tree, name, recursive=True)
        for call in ast.walk(method):
            if isinstance(call, ast.Call) and getattr(call.func, "id", "") == "_db_ready":
                call.func.id = "_event_database"
                call.args = [ast.Name("ev", ast.Load())]
                call.keywords = [ast.keyword("write", ast.Constant(name in writes)),
                                 ast.keyword("optional", ast.Constant(name == "resolve_quote"))]
        if name in writes:
            # A missing SQL capability must not be reported as a successful
            # record/claim. The independent best-effort purge remains native.
            for attempt in (n for n in method.body if isinstance(n, ast.Try)):
                if "purge_outbound_expired" not in ast.unparse(attempt):
                    attempt.handlers[0].body = ast.parse("raise").body
    return ast.unparse(tree).encode()
