"""Keep the pinned MCP schema and row operations behind private worker grants."""

import ast

from sayu_build.ai.store import _models


def credential_store(raw):
    tree = ast.parse(raw)
    tree.body = [n for n in tree.body if not (
        isinstance(n, ast.ImportFrom) and n.module in {"gsuid_core.config", "gsuid_core.utils.database.base_models"}
        or isinstance(n, ast.Import) and n.names[0].name in {"base64", "hashlib"}
        or isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "_table_ensured"
    )]
    tree.body[:1] = ast.parse('''
"""MCP 用户凭据按当前适配器和用户隔离。加解密仅使用本代运行时授权的 Fernet 能力。

私聊账号授权内，密钥不可用时仍可读取自己的元数据和撤销绑定。配置级列表和删除也只覆盖当前用户。
"""
from gsuid_core import ai_core as _ai
from gsuid_core.utils.database.base_models import Bind
from plugin_ai.credentials import (
    credential_session as _session, check_session as _check_session,
    ensure_table as _ensure_table, require_identity as _identity,
)
with_read_session = _session(_ai.check_active, write=False)
with_session = _session(_ai.check_active, write=True)
''').body
    for fn in tree.body:
        name = getattr(fn, "name", "")
        if name == "_fernet":
            # The native REGISTER_CODE belongs to the host. Only a runtime
            # capability may use a cipher. Do not read or persist a key here.
            fn.body = ast.parse("""
_ai.check_active()
cipher = vars(_ai).get("_mcp_cipher")
if cipher is None:
    raise _Unsupported("MCP credential provider is unavailable")
return cipher
""").body
        elif name == "_decrypt":
            block = next(n for n in fn.body if isinstance(n, ast.Try))
            block.handlers.insert(0, ast.ExceptHandler(type=ast.Name(id="_Unsupported"), body=[ast.Raise()]))
        elif name == "_select_row":
            fn.body[:0] = ast.parse("_check_session(session)\n_identity(bot_id, user_id)").body
        elif name in ("get_creds", "masked_summary"):
            fn.body[1:1] = ast.parse("if row.creds_json: _identity(row.bot_id, row.user_id)").body
        elif name == "MCPUserCredential":
            ensure = next(n for n in fn.body if getattr(n, "name", "") == "ensure_table")
            ensure.body = ast.parse("_ai.check_active()\nawait _ensure_table(cls, session)\n_ai.check_active()").body
    _models(tree, "ai-mcp", "Bind")
    # Only these model methods get a credential transaction. Module-level
    # decorator imports keep their ordinary ORM behavior.
    tree.body.extend(ast.parse(
        "from gsuid_core.utils.database.base_models import with_read_session, with_session"
    ).body)
    return ast.unparse(tree).encode()
