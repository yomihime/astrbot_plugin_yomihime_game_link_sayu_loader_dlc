"""Keep native meme joins and transitions in one private SQLModel registry."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.ai.store import _models
from sayu_build.orm import DIGEST, PATH
from sayu_build.sign import verified_source


def _sessions(cls):
    for fn in cls.body:
        if not isinstance(fn, ast.AsyncFunctionDef):
            continue
        offset = int(ast.get_docstring(fn) is not None)
        fn.body[offset:offset] = ast.parse("_check_active()").body
        if len(fn.decorator_list) == 1:
            # The two system-pack entrypoints take the upstream lock and
            # delegate to a transactional classmethod.
            continue
        method, session = fn.decorator_list
        if method.id != "classmethod" or session.id not in {"with_session", "with_read_session"}:
            raise ValueError(f"unexpected meme session decorator on {fn.name}")
        write = session.id == "with_session"
        fn.decorator_list = [method]
        if fn.args.args.pop(1).arg != "session":
            raise ValueError(f"unexpected meme method signature on {fn.name}")
        guard = ""
        if fn.name == "insert_record":
            guard = "_store.check_record(record)"
        elif fn.name == "update_record":
            guard = "update_data = _store.checked_fields(update_data)"
        elif fn.name in {"match_terms", "upsert_term"}:
            guard = "_store.check_knowledge(bot_id, scope_key)"
        elif fn.name == "bump_hit":
            hit = next(i for i, node in enumerate(fn.body) if isinstance(node, ast.If))
            fn.body[hit + 1:hit + 1] = ast.parse("_store.check_knowledge(row.bot_id, row.scope_key)").body
        anchor = "AiMemePack" if cls.name == "PackStore" else cls.name
        block = ast.parse(f"async with _store.transaction({anchor}, write={write}) as session: pass").body[0]
        block.body = ast.parse(guard).body + fn.body[offset + 1:]
        fn.body[offset + 1:] = [block]


def storage(pack_source, record_source):
    pack = ast.parse(pack_source)
    models = ast.parse(record_source)
    for tree in (pack, models):
        tree.body = [n for n in tree.body if getattr(n, "module", "") != "gsuid_core.utils.database.base_models"]
        start = next(i for i, node in enumerate(tree.body) if isinstance(node, ast.Import))
        tree.body[start:start] = ast.parse("from plugin_ai import meme_store as _store").body
        for cls in tree.body:
            if isinstance(cls, ast.ClassDef):
                _sessions(cls)

    tables = [n for n in pack.body if isinstance(n, ast.ClassDef) and n.bases]
    # SQLite reports a rowid-only read without a database name. Keep the
    # existing authorizer and make the migration key a concrete column.
    migration = next(n for n in tables if n.name == "AiMemePackMigration")
    migration.body[:0] = ast.parse("__table_args__ = {'sqlite_with_rowid': False}").body
    pack.body = [n for n in pack.body if n not in tables]
    pack.body.extend(ast.parse("from .models import " + ", ".join(n.name for n in tables)).body)

    # Only inherit the two native columns. Generic BaseBotIDModel mutation
    # helpers would bypass the dictionary's adapter and scope checks.
    base = ast.parse(verified_source(REFERENCE, PATH, DIGEST, commit=COMMIT))
    knowledge = next(n for n in models.body if getattr(n, "name", "") == "AiMemeKnowledge")
    knowledge.bases = [ast.Name("SQLModel", ast.Load())]
    knowledge.body[1:1] = [
        field for cls in base.body if getattr(cls, "name", "") in {"BaseIDModel", "BaseBotIDModel"}
        for field in cls.body if isinstance(field, ast.AnnAssign) and field.target.id in {"id", "bot_id"}
    ]
    models.body.insert(1, next(n for n in base.body if getattr(n, "name", "") == "escape_like"))
    models.body.extend(ast.parse("from sqlalchemy import UniqueConstraint").body)
    models.body.extend(tables)
    _models(models, "ai-persona", "SQLModel")

    record = next(n for n in models.body if getattr(n, "name", "") == "AiMemeRecord")
    # COUNT(*) without a WHERE also issues an unattributed rowid read.
    # The non-null primary key counts exactly the same records.
    for node in ast.walk(record):
        if isinstance(node, ast.Call) and not node.args and ast.unparse(node.func) == "func.count":
            node.args = [ast.parse("cls.meme_id", mode="eval").body]
    # The image-only worker has no database installation. Keep its plain
    # record fields and scoring property without advertising SQL methods.
    first = next(i for i, n in enumerate(record.body) if isinstance(n, ast.AsyncFunctionDef))
    conditional = ast.parse("if _store.installed(): pass").body[0]
    conditional.body = record.body[first:]
    record.body[first:] = [conditional]
    return {
        "models": ast.unparse(models),
        "pack_model": ast.unparse(pack),
        "database_model": "from .models import AiMemeRecord, AiMemeKnowledge, _keyword_like_patterns",
    }
