"""Package the pinned native SQLModel declarations, independently of GsCore's DB driver."""

import ast
import builtins
import hashlib
import symtable
from pathlib import Path
from urllib.request import urlopen

from image_assets import BASE
from current_reference import REFERENCE, COMMIT

PATH = "gsuid_core/utils/database/base_models.py"
DIGEST = "dc3ba64fb588fe9f01dcdf63771e8252d71748ed7472ba3e161afbee740e17d8"
ACCOUNT_PATH = "gsuid_core/utils/database/models.py"
ACCOUNT_DIGEST = "4cbcd3da0c1f5d97e2647f3a47aa364d83b9e6711ad33c48fe79158e91a5bf11"
CURRENT_BASE = f"https://raw.githubusercontent.com/Genshin-bots/gsuid_core/{COMMIT}/"
GATE_PATH = "gsuid_core/utils/database/write_gate.py"
GATE_DIGEST = "32c0b8fe5fbcc6517224f3c1152d7d83d1f8035fed8c6d782a7375f1c9f06833"
SWITCH_PATH = "gsuid_core/utils/database/config_switch.py"
SWITCH_DIGEST = "1d9be8888b018e51d4e1199292a30a5d0e75d80a553b70c5c8eca9916459b1c8"
ADMIN_DIGEST = "0fc310fdd740061f48e7a14ef104bff114a5035d23178b396b6002ed3ca67092"
CSV_DIGEST = "54ad33ef547c2586a980e9ed7d77f28f5f1a02ae7ab56f0c1b6904a92de9b38b"
CLASSES = ("BaseIDModel", "BaseBotIDModel", "BaseModel", "Bind", "User", "Cache", "Push")
PRELUDE = '''"""Native SQLModel classes from Genshin-bots/gsuid_core, commit
66095097a4ff6d8f92d47840d70c241dc49f408e. Source gsuid_core/utils/database/base_models.py.
GPL-3.0, see licenses/gsuid_core-COPYING.txt. Session and driver supplied by Loader.
"""
from typing import Any, ClassVar, Dict, List, Optional, Sequence, Type, TypeVar
from sqlmodel import SQLModel, Field, col, and_, delete, select, update
from sqlalchemy import MetaData, inspect
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.schema import CreateTable
from sqlalchemy.orm.attributes import InstrumentedAttribute
from sqlalchemy.sql.expression import func, null, true
from plugin_orm import with_read_session, with_session, logger
from gsuid_core.i18n import t as i18n_t

T = TypeVar("T")
_ModelT = TypeVar("_ModelT", bound=SQLModel)
T_BaseModel = TypeVar("T_BaseModel", bound="BaseModel")
T_BaseIDModel = TypeVar("T_BaseIDModel", bound="BaseIDModel")
T_User = TypeVar("T_User", bound="User")
T_Bind = TypeVar("T_Bind", bound="Bind")
T_Cache = TypeVar("T_Cache", bound="Cache")
T_Push = TypeVar("T_Push", bound="Push")
_UPSERT_CHUNK = 400
_db_type = "sqlite"
'''


def _verified_source(reference, path, digest, *, base=BASE):
    if reference is not None and Path(reference).is_dir():
        raw = (Path(reference) / path).read_bytes()
    else:
        with urlopen(base + path, timeout=30) as stream:
            raw = stream.read(256 * 1024)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("native SQLModel declarations checksum mismatch")
    return raw.decode("utf-8")


def management_declarations(reference):
    """Keep the pinned table DTOs, SQL filters and CSV codecs independent of the DB driver."""
    ports = {}
    for module, digest in (("admin_api", ADMIN_DIGEST), ("csv_import", CSV_DIGEST)):
        path = f"gsuid_core/utils/database/{module}.py"
        source = _verified_source(reference, path, digest)
        parts = [f'"""GsCore 0.12.2 (96cd7353), {path}. GPL-3.0, see licenses/gsuid_core-COPYING.txt."""']
        for node in ast.parse(source).body:
            if isinstance(node, ast.ImportFrom) and node.module in {
                "gsuid_core.utils.database.base_models",
                "gsuid_core.utils.database.write_gate",
            }:
                continue
            name = getattr(node, "name", None)
            if module == "admin_api" and (
                isinstance(node, ast.AsyncFunctionDef) or name == "_collect_admin_models"
            ):
                continue
            if module == "csv_import" and name in {
                "_server_engine", "_commit_in_session", "_commit_import",
            }:
                continue
            if not isinstance(node, ast.Expr):
                parts.append(ast.unparse(node))
        if module == "admin_api":
            parts.append(
                "from plugin_admin_data import (_collect_admin_models, iter_table_csv, "
                "get_table_data, create_record, update_record, delete_record)"
            )
        else:
            parts.append("from plugin_admin_data import _commit_import")
        body = "\n\n".join(parts) + "\n"
        compile(body, path, "exec")
        ports[f"plugin_db_ports/{module}.py"] = body.encode("utf8")
    return ports


def verified_orm_models(reference=None):
    from database_assets import database_ports

    source = _verified_source(REFERENCE, PATH, DIGEST, base=CURRENT_BASE)
    # install_orm binds the shared base to this generation's core_db after the
    # public package has been constructed. Never capture the previous runtime.
    source = source.replace("__db_bind__: ClassVar[DatabaseBind] = core_db", "__db_bind__: ClassVar")
    names = (
        "_mapped_column", "get_all_table_ddl", "get_simple_schema_info", "is_sqlite_backend", "escape_like", *CLASSES
    )
    nodes = {
        node.name: node
        for node in ast.parse(source).body
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef, ast.ClassDef))
    }
    body = (
        PRELUDE
        + "\n\n"
        + "\n\n".join(ast.get_source_segment(source, nodes[name]) for name in names)
        + "\n"
    )
    table = symtable.symtable(body, PATH, "exec")
    defined = {
        s.get_name() for s in table.get_symbols() if s.is_imported() or s.is_assigned()
    }
    todo = [table]
    while todo:
        scope = todo.pop()
        for symbol in scope.get_symbols():
            key = symbol.get_name()
            if (
                symbol.is_global()
                and symbol.is_referenced()
                and key not in defined
                and not hasattr(builtins, key)
            ):
                raise ValueError(
                    f"missing dependency for native SQLModel declarations: {key}"
                )
        todo.extend(scope.get_children())
    accounts = _verified_source(REFERENCE, ACCOUNT_PATH, ACCOUNT_DIGEST, base=CURRENT_BASE)
    account_source = _verified_source(
        REFERENCE,
        "gsuid_core/utils/database/_legacy_mihoyo_models.py",
        "e90fa62d8f844c6b5e47a5d682d6e33ca96485121f4d7a4f9d2ca3a35c3033f9",
        base=f"https://raw.githubusercontent.com/Genshin-bots/gsuid_core/{COMMIT}/",
    )
    declarations = [
        ast.get_source_segment(account_source, cls)
        for cls in ast.parse(account_source).body
        if isinstance(cls, ast.ClassDef) and cls.name in ("GsUser", "GsUID", "GsCache", "GsPush")
    ] + [
        ast.get_source_segment(accounts, cls)
        for cls in ast.parse(accounts).body
        if isinstance(cls, ast.ClassDef) and cls.name in ("CoreTag", "CoreGroup", "CoreUser")
    ]
    if len(declarations) != 7:
        raise ValueError("missing native account declarations")
    # Include the native table, loop-local lock and provisioning transaction.
    # The outbound transport is supplied separately by the target adapter.
    table = next(node for node in ast.parse(accounts).body
                 if isinstance(node, ast.ClassDef) and node.name == "Subscribe")
    send = next(node for node in table.body
                if isinstance(node, ast.AsyncFunctionDef) and node.name == "send")
    start = next(node for node in ast.parse(accounts).body if isinstance(node, ast.AnnAssign)
                 and getattr(node.target, "id", "") == "_OWNER_SUBSCRIBE_LOCK")
    declarations.append("\n".join(accounts.splitlines()[start.lineno - 1:send.lineno - 1]))
    # Reuse the native field definitions, without mapping another SQL table.
    binding = next(
        node
        for node in ast.parse(account_source).body
        if isinstance(node, ast.ClassDef) and node.name == "GsBind"
    )
    # Use the pinned fields without inheriting unscoped ORM operations.
    fields = [
        ast.get_source_segment(source, node)
        for name in ("BaseIDModel", "BaseBotIDModel", "BaseModel", "Bind")
        for node in nodes[name].body
        if isinstance(node, ast.AnnAssign) and node.target.id != "__db_bind__"
    ] + [
        ast.get_source_segment(account_source, node)
        for node in binding.body
        if isinstance(node, ast.AnnAssign)
    ]
    bind_fields = "class GsBindFields(SQLModel):\n" + "".join(
        "    " + field + "\n" for field in fields
    )
    account_models = (
        '"""Pinned gsuid_core account declarations. GPL-3.0, see licenses/gsuid_core-COPYING.txt."""\n'
        "import asyncio\nfrom typing import Dict, List, Optional, Sequence, Type\n"
        "from gsuid_core.models import Event\n"
        "from sqlmodel import SQLModel, Field, col, delete, select, update, or_\n"
        "from sqlalchemy import Index, UniqueConstraint, distinct, func, case, Row\n"
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from gsuid_core.i18n import t\nfrom gsuid_core.logger import logger\n"
        "from plugin_orm import with_read_session, with_session\n"
        "from plugin_orm_models import BaseBotIDModel, BaseIDModel, BaseModel, Cache, Push, User\n\n"
        + f"# Account declarations from gsuid_core {COMMIT}\n"
        + next(ast.unparse(n) for n in ast.parse(accounts).body if isinstance(n, ast.Assign)
               and getattr(n.targets[0], "id", "") == "_GROUP_COUNT_UPDATE_CHUNK") + "\n"
        + bind_fields
        + "\n\n"
        + "\n\n".join(declarations)
        + "\n"
    )
    budget_port = [
        '"""SQLite driver cancellation from pinned GsCore 0.12.5. GPL-3.0."""',
        "import asyncio",
        "from collections.abc import Coroutine",
        "import aiosqlite",
        "from sqlalchemy.ext.asyncio import AsyncSession",
        "from gsuid_core.logger import logger",
        "from gsuid_core.i18n import t as i18n_t",
    ]
    budget_names = {
        "DatabaseWriteTimeout", "_SqliteDriverLease", "_budget_label", "_consume_task_exception",
        "_capture_sqlite_driver", "_interrupt_driver", "_close_driver", "_track_close",
        "_run_driver_op", "_close_driver_bounded", "_stop_write_task",
        "_WRITE_BUDGET_S", "_WRITE_ABORT_GRACE_S", "_CLOSE_DEADLINE_S", "_LINGERING_CLOSES",
    }
    for node in ast.parse(source).body:
        name = getattr(node, "name", None)
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            name = node.target.id
        if name in budget_names:
            budget_port.append(ast.get_source_segment(source, node))
            budget_names.remove(name)
    if budget_names:
        raise ValueError("missing pinned SQLite cancellation implementation")
    return {
        **database_ports(lambda path, digest: _verified_source(REFERENCE, path, digest, base=CURRENT_BASE)),
        **management_declarations(reference),
        "plugin_orm_models.py": body.encode("utf-8"),
        "plugin_account_models.py": account_models.encode("utf-8"),
        "plugin_db_ports/config_switch.py": _verified_source(reference, SWITCH_PATH, SWITCH_DIGEST).encode("utf-8"),
        "plugin_db_ports/write_gate.py": _verified_source(reference, GATE_PATH, GATE_DIGEST).encode("utf-8"),
        "plugin_db_budget.py": "\n\n".join(budget_port).encode("utf-8"),
    }
