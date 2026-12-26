"""Pinned AI journal, relationship and routing helpers for a private worker."""

import ast

from sayu_build.ai import outbound
from sayu_build.ai.store import _models
from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


DIGESTS = {
    **outbound.DIGESTS,
    "migrations/persona_scope_v1.py": "49a98ef3f6a49928d0532b0904303fc2a8c0f81bf7a5c1d7875dd7a83ebd1dab",
    "migrations/cross_group_isolation_v1.py": "808b5b393a8b377ae9e1ce047b6abe7354e23cd5c1b8e133c4c0e4c8133eb74c",
    "classifier/__init__.py": "501b3428645331e5c9d24f49adc88565204d51b9c2db45bbe21c61a586f8f03e",
    "classifier/turn_router.py": "d02826150b806f7eb41415be0399d90aae42d3d1cbcb4c425c5f66c4a71f8017",
    "database/__init__.py": "ff1188e5190048d896ba52ae6dc75d271693d2bd83f01be51b394695c64e4ae4",
    "database/models.py": "7566a9f1c09fc92bacd0467bc8e9ca7f355df3dced2670c4cd1ecea1bf2025ab",
    "journal/__init__.py": "050522a6abed89e0735ac22f4eec8e29385e1db13a6963acf8cafc08d2b5cb96",
    "journal/storage.py": "81c3cb27d936dd14e48e6ae6bd8d099e3e33db01fd5427771dcab03490c053df",
    "journal/manager.py": "675e2d8a8f383cac241be7b1d279ca33b7be62232e04e4a3c1279405bb6b8a0d",
    "journal/dream.py": "446cb70fbdb32ab5618ee4652ccaf0b65badcd80f978a42cc5cd7159df451e0b",
    "journal/sanitizer.py": "19ddc0c3c6625716e8d5eaadc50286dc1a233bc11d2cedd986cfa8805ccef6d7",
    "relationship/__init__.py": "a2179c28710ebfadb53b26ab0506cee3c2a76f183f6115989af9f59d2bab3983",
    "relationship/engine.py": "ea17db0a5688ed835de5b32a3d0a76e6166428562d9177c297e125aa6031159f",
    "relationship/signals.py": "04e3388285da413d9090b7fbbb5dced7ea6612703228f7e375327371ca184474",
    "relationship/view.py": "c12bc5279f87d537efc159c2a1a2402a2b8b7f9ee8a128a3355ed7c00f8991c0",
    "relationship/zones.py": "a5e6fb2c16ac2e5fa0e57440545ed5255dee50f5c53a86fa036e745ed131c3e9",
    "prompt_group/__init__.py": "0fe68bfc76dd53037bd1e950c21f1c45e61210322202c9fe5a31c0c8587317dd",
}


def source(name):
    return verified_source(REFERENCE, "gsuid_core/ai_core/" + name, DIGESTS[name], commit=COMMIT)


def _relationship_table(tree):
    from sayu_build.ai.knowledge import knowledge_table

    code = tree.body
    cls = next(n for n in tree.body if getattr(n, "name", "") == "UserFavorability")
    tree.body = tree.body[:tree.body.index(cls) + 1]
    # Keep operations that run entirely on the caller's private database.
    cls.body = [n for n in cls.body if not isinstance(n, ast.AsyncFunctionDef)
                or any(getattr(d, "id", "") == "with_read_session" for d in n.decorator_list)
                or n.name in {"create_user_favorability", "get_or_create_user_favorability",
                              "update_dyadic_contract", "apply_settlement", "record_proactive_dm_sent",
                              "reassign_legacy_persona"}]
    _models(tree, "ai-relationship", "BaseModel")
    outbound.activity(tree, code)
    # SQLite may omit the database name in its authorization callback for
    # COUNT(*) and COUNT(rowid). Both models have a non-null persona_name.
    # Counting it keeps the database, table and column checks intact.
    for call in ast.walk(tree):
        if (isinstance(call, ast.Call) and not call.args and isinstance(call.func, ast.Attribute)
                and call.func.attr == "count" and getattr(call.func.value, "id", "") == "func"):
            call.args = [ast.parse("col(cls.persona_name)", mode="eval").body]
    knowledge_table(tree, code)


_PRIVATE = {"JOURNAL_DIR", "_SHARD_CACHE", "_SHARD_LOCKS", "_SHARD_UPDATE_TS", "_RECENT_ENTRY_TS"}


class _Journal(ast.NodeTransformer):
    """Keep native formatting and file layout, checking every file operation."""

    def visit_AnnAssign(self, node):
        if getattr(node.target, "id", "") in _PRIVATE:
            return None
        return self.generic_visit(node)

    def visit_Name(self, node):
        if node.id in _PRIVATE:
            return ast.parse(f"_scope.current().{node.id}", mode="eval").body
        return node

    def visit_ImportFrom(self, node):
        if node.module == "gsuid_core.pool":
            return None
        if node.module == "gsuid_core.ai_core.journal.storage":
            node.names = [n for n in node.names if n.name not in _PRIVATE]
        return node

    def visit_Call(self, node):
        self.generic_visit(node)
        if not isinstance(node.func, ast.Attribute):
            return node
        name, path = node.func.attr, node.func.value
        if name in {"mkdir", "write_text"}:
            method = "save" if name == "write_text" else name
            return ast.Call(ast.parse(f"_scope.{method}", mode="eval").body, [path, *node.args], node.keywords)
        if name == "replace" and len(node.args) == 1:
            node.args[0] = self.checked(node.args[0], write=True)
            node.func.value = self.checked(path, write=True)
        elif name in {"stat", "is_dir", "is_file", "exists", "open", "read_text", "glob", "iterdir", "unlink"}:
            writing = name == "unlink" or name == "open" and ast.literal_eval(node.args[0]) != "r"
            node.func.value = self.checked(path, write=writing)
        return node

    @staticmethod
    def checked(path, *, write=False):
        return ast.Call(ast.parse("_scope.checked", mode="eval").body, [path], [ast.keyword("write", ast.Constant(write))])


def _journal(tree, name, declarations):
    if name == "journal/dream.py":
        tree = ast.parse(declarations(source(name), """from __future__ import annotations
import json, re
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import List, TypedDict, Sequence
from .storage import _scope, _tz_dt, to_thread, _is_user_shard, _append_jsonl_sync
from .sanitizer import truncate_at_boundary
""", """
_ARCHIVE_KEY_RE ArchiveRecord read_journal_archive_sync logical_sleep_date current_month_str
archive_shard_entries _JSON_FENCE_RE DreamSlots GroundTruthDigest rule_rollover_shard _parse_dream_slots_output
compact_journal check_and_compact_all_journals init_journal_scheduler stop_journal_scheduler
"""))
        for node in tree.body:
            if getattr(node, "name", "") == "archive_shard_entries":
                node.body[1:1] = ast.parse("archives_dir = _scope.archives(archives_dir, write=True)").body
            elif isinstance(node, ast.AsyncFunctionDef):
                node.body = ast.parse("raise _Unsupported('journal consolidation requires a host AI service')").body
    elif name == "journal/storage.py":
        index = next(i for i, n in enumerate(tree.body) if isinstance(n, ast.AnnAssign))
        tree.body[index:index] = ast.parse("""
from plugin_ai.journal import journal_scope
_scope = journal_scope(AI_CORE_PATH, _check_active)
to_thread = _scope.local
""").body
        tree.body.extend(ast.parse("""
def __getattr__(name):
    if name == "JOURNAL_DIR":
        return _scope.current().JOURNAL_DIR
    raise AttributeError(name)
""").body)
    elif name == "journal/manager.py":
        pos = next(i for i, n in enumerate(tree.body) if isinstance(n, ast.FunctionDef))
        tree.body[pos:pos] = ast.parse("from .storage import _scope, to_thread").body
        for node in tree.body:
            if getattr(node, "name", "") in ("_archive_single_legacy_self_sync", "archive_and_reset_legacy_self_shards"):
                node.body[1:1] = ast.parse("_scope.current(write=True)").body
            if getattr(node, "name", "") == "get_journal_path":
                for ret in ast.walk(node):
                    if isinstance(ret, ast.Return):
                        ret.value = _Journal.checked(ret.value)
            if getattr(node, "name", "") in ("record_journal_entry", "save_journal_content",
                                             "save_journal_content_async"):
                node.body[1:1] = ast.parse("_scope.current(write=True)").body
    return _Journal().visit(tree)


class _MigrationState(ast.NodeTransformer):
    """Keep native cached markers in the same partition as their private stores."""

    fields = {"_watermark_ts": "watermark_ts", "_legacy_owner": "legacy_owner"}

    def visit_AnnAssign(self, node):
        if getattr(node.target, "id", "") in self.fields:
            return None
        return self.generic_visit(node)

    def visit_Global(self, node):
        return None if len(node.names) == 1 and node.names[0] in self.fields else node

    def visit_Name(self, node):
        if node.id not in self.fields:
            return node
        return ast.Attribute(ast.parse("_scope.current()", mode="eval").body, self.fields[node.id], node.ctx)


def add_journal_api(files, declarations, guarded):
    for name in DIGESTS:
        tree = ast.parse(source(name))
        if name == "database/outbound.py":
            outbound.ledger(tree)
        elif name.startswith("migrations/"):
            tree.body.insert(2, ast.parse("from ..journal.storage import _scope").body[0])
            tree = _MigrationState().visit(tree)
            if name == "migrations/persona_scope_v1.py":
                method = next(n for n in tree.body if getattr(n, "name", "") == "migrate_legacy_persona_scopes")
                start = next(i for i, n in enumerate(method.body) if isinstance(n, ast.Try))
                method.body[start:start] = ast.parse("from plugin_ai.journal import authorize_migration\nauthorize_migration()").body
                method.body[start + 2].handlers.insert(
                    0, ast.ExceptHandler(type=ast.Name("_Unsupported"), body=[ast.Raise()])
                )
        elif name == "memory/retrieval/relevance.py":
            outbound.relevance(tree)
        elif name == "database/models.py":
            _relationship_table(tree)
        elif name == "relationship/engine.py":
            method = next(n for n in tree.body if getattr(n, "name", "") == "apply_admin_set")
            method.body = ast.parse("raise _Unsupported('score administration requires a host master grant')").body
        elif name == "relationship/view.py":
            for node in ast.walk(tree):
                if isinstance(node, ast.Try):
                    node.handlers.insert(0, ast.ExceptHandler(ast.Name("_Unsupported", ast.Load()), None, [ast.Raise()]))
        elif name in ("journal/storage.py", "journal/manager.py", "journal/dream.py"):
            tree = _journal(tree, name, declarations)
        code = guarded(ast.unparse(tree), name)
        compile(code, name, "exec")
        target = "plugin_ai_resources/" + name
        files[target.rpartition("/")[0] + "/"] = b""
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        files[target] = notice.encode() + code
