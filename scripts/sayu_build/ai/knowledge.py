"""Bind the native knowledge index and manual document rows to one delivery partition."""

import ast

from sayu_build.ai.store import _models


def _prepend(fn, code):
    pos = int(ast.get_docstring(fn) is not None)
    fn.body[pos:pos] = ast.parse(code).body


def knowledge_table(tree, code):
    model, = (n for n in code if getattr(n, "name", "") == "AIKnowledgeChunk")
    table = ast.parse("""
from plugin_ai.store import state_session as _knowledge_session
from plugin_ai.planning import private_session as _private_session
_knowledge_write = _private_session("ai-knowledge", _check_active, write=True)
""")
    for method in model.body:
        if not isinstance(method, ast.AsyncFunctionDef):
            continue
        if method.name == "ensure_table":
            # The ORM publishes the empty template on the first authorized
            # access. It owns all DDL, including upgrades of existing stores.
            method.body = ast.parse("""
async with _knowledge_session(cls, partition="ai-knowledge") as session:
    await session.execute(select(cls.id).limit(0))
""").body
        else:
            method.body = [stmt for stmt in method.body if not (
                isinstance(stmt, ast.ImportFrom) and stmt.names[0].name == "async_maker"
                or isinstance(stmt, ast.Expr) and ast.unparse(stmt) == "await cls.ensure_table()"
            )]
        _prepend(method, "_check_active()")
        for decorator in method.decorator_list:
            if getattr(decorator, "id", "") == "with_session":
                decorator.id = "_knowledge_write"
        for node in ast.walk(method):
            if isinstance(node, ast.AsyncWith) and ast.unparse(node.items[0].context_expr) == "async_maker()":
                node.items[0].context_expr = ast.parse(
                    "_knowledge_session(cls, partition='ai-knowledge')", mode="eval"
                ).body
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "func.count":
                node.args = [ast.parse("col(cls.id)", mode="eval").body]
    table.body.append(model)
    _models(table, "ai-knowledge", "SQLModel", private_name="_PrivateKnowledge")
    tree.body.extend(table.body)


def knowledge(source, declarations):
    tree = ast.parse(source)
    functions = {fn.name: fn for fn in tree.body if isinstance(fn, ast.AsyncFunctionDef)}
    # Do not let a missing client initialize host embedding services. Check
    # ownership before SQL writes or a provider's dimension/budget is read.
    tree.body.extend(ast.parse("""
def _store(write=False):
    _check_active()
    client = _local.client()
    if client is None or _local.embedding_model() is None:
        raise _Unsupported("knowledge requires the current private vector store and embedding model")
    return _local.checked(client, write=write)
""").body)
    functions["_ensure_knowledge_client"].body = ast.parse("await init_knowledge_collection()").body
    for name, fn in functions.items():
        if name.startswith("_") or name in ("sync_knowledge", "iter_export_manual_knowledge"):
            continue
        read_only = name.startswith(("get_", "list_", "query_", "search_", "iter_"))
        _prepend(fn, f"_store(write={not read_only})")
    # Async generators must not hand the next private record to another
    # owner even if the first caller has already materialized the SQL rows.
    export = functions["iter_export_manual_knowledge"]
    loop, = (stmt for stmt in export.body if isinstance(stmt, ast.For))
    _prepend(export, "_client = _store()")
    loop.body[:0] = ast.parse("_local.checked(_client)").body

    # Manual knowledge and its embeddings share an actor + route. The
    # cognition world graph has broader scope and receives no private text.
    tree.body.extend(ast.parse("""
async def _preflight(rows):
    from gsuid_core.ai_core.cognition.hub import _mount_manual_doc, MountStats
    for row in rows:
        if row.source != "manual":
            raise _Unsupported("only private manual documents may be imported")
        await _mount_manual_doc(row.doc_id, [row], MountStats())

async def _protect_plugins(ids):
    if not ids:
        return
    match = MatchAny(any=sorted(ids))
    filters = Filter(
        must=[FieldCondition(key="source", match=MatchValue(value="plugin"))],
        should=[FieldCondition(key=key, match=match) for key in ("id", "doc_id")],
    )
    found = await _store(write=True).count(collection_name=KNOWLEDGE_COLLECTION_NAME, count_filter=filters)
    if found.count:
        raise _Unsupported("manual operations cannot overwrite registered plugin knowledge")
""").body)
    for name, rows in (("add_knowledge_document", "rows"), ("add_manual_knowledge_to_db", "[row]"),
                       ("import_manual_knowledge", "rows")):
        fn = functions[name]
        index = next(i for i, n in enumerate(fn.body) if isinstance(n, ast.Assign)
                     and "_embed_and_upsert_chunks" in ast.unparse(n.value))
        fn.body[index:index] = ast.parse(f"await _preflight({rows})").body
    embed = functions["_embed_and_upsert_chunks"]
    before = next(i for i, n in enumerate(embed.body) if ast.unparse(n) == "await AIKnowledgeChunk.upsert_many(expanded)")
    embed.body[before:before] = ast.parse(
        "await _protect_plugins(expanded_ids | set(retire_ids) | {row.doc_id for row in expanded})"
    ).body
    for name, field in (("delete_manual_knowledge_from_db", "entity_id"), ("delete_knowledge_document", "doc_id"),
                        ("update_manual_knowledge_in_db", "entity_id")):
        _prepend(functions[name], f"await _protect_plugins({{{field}}})")
    return tree
