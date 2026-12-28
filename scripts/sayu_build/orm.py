"""Package the pinned native SQLModel declarations, independently of GsCore's DB driver."""

import ast
import builtins
import hashlib
import symtable
from pathlib import Path
from urllib.request import urlopen

from sayu_build.image import BASE
from current_reference import REFERENCE, COMMIT

PATH = "gsuid_core/utils/database/base_models.py"
DIGEST = "91bf12e21616c91395ec7394e01c3f095dbc845e09b7972476d2f33c0ca018f8"
ACCOUNT_PATH = "gsuid_core/utils/database/models.py"
ACCOUNT_DIGEST = "4cbcd3da0c1f5d97e2647f3a47aa364d83b9e6711ad33c48fe79158e91a5bf11"
CURRENT_BASE = f"https://raw.githubusercontent.com/Genshin-bots/gsuid_core/{COMMIT}/"
GATE_PATH = "gsuid_core/utils/database/write_gate.py"
GATE_DIGEST = "32c0b8fe5fbcc6517224f3c1152d7d83d1f8035fed8c6d782a7375f1c9f06833"
SWITCH_PATH = "gsuid_core/utils/database/config_switch.py"
SWITCH_DIGEST = "1d9be8888b018e51d4e1199292a30a5d0e75d80a553b70c5c8eca9916459b1c8"
ADMIN_DIGEST = "df002bf56dc5b1912e12511a6625923c3cc303c58354063302190e9c35f31b2a"
CSV_DIGEST = "ae636c733d3625441b1476eb0326a2d138c294192c860e5cc643b7063d8d0518"
CONSOLE_DIGEST = "4c88bc37ddcce265bc34a96fea6e7f592d22fb772af678b01c376ec6c3c61833"
STARTUP_DIGEST = "89448ac71a02888ab73f6128383c3bfbc85d174a6d6ca00d7b390b48564fb2a4"
CLASSES = ("BaseIDModel", "BaseBotIDModel", "BaseModel", "Bind", "User", "Cache", "Push")
PRELUDE = f'''"""Native SQLModel classes from Genshin-bots/gsuid_core, commit
{COMMIT}. Source gsuid_core/utils/database/base_models.py.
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


def _plugin_tables(node):
    # Keep native candidate validation and two-pass bind/name disambiguation.
    # Only enumerate pages registered by the active plugin, never host tables.
    add = next(i for i, n in enumerate(node.body) if getattr(n, "name", "") == "_add_candidate")
    publish = next(i for i, n in enumerate(node.body)
                   if isinstance(n, ast.For) and getattr(n.iter, "id", "") == "candidates")
    node.body[add + 1:publish] = ast.parse("""
_check()
for plugin_name, pages in site.plugins_page.items():
    for page in pages:
        _add_candidate(plugin_name, page)
""").body


def _managed_call(node):
    # Retain signatures and the module's original generation across a reload.
    args = ", ".join(arg.arg for arg in node.args.args)
    call = f"_managed.{node.name}({args})"
    body = (f"async for chunk in {call}:\n    yield chunk" if node.name == "iter_table_csv"
            else f"return await {call}")
    node.body = ast.parse("_check()\n" + body).body


def private_console_models():
    """Give the plugin's WebUser table its own metadata and lifecycle database."""
    path = "gsuid_core/utils/database/auth_models.py"
    tree = ast.parse(_verified_source(REFERENCE, path, CONSOLE_DIGEST, base=CURRENT_BASE))
    model, = (node for node in tree.body if isinstance(node, ast.ClassDef))
    if model.name != "WebUser" or [ast.unparse(base) for base in model.bases] != ["BaseIDModel"]:
        raise ValueError("unexpected console table")
    index = tree.body.index(model)
    tree.body[index:index] = ast.parse("""
from sqlalchemy.orm import registry as _registry
class _ConsoleModel(BaseIDModel, registry=_registry()):
    pass
""").body
    model.bases = [ast.Name(id="_ConsoleModel", ctx=ast.Load())]
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, {path}, GPL-3.0, see licenses/gsuid_core-COPYING.txt\n"
    return (notice + ast.unparse(tree) + "\n").encode()


def startup_declarations():
    source = _verified_source(
        REFERENCE, "gsuid_core/utils/database/startup.py", STARTUP_DIGEST, base=CURRENT_BASE
    )
    names = {"CORE_DATABASE_MODEL_MODULES", "AI_DATABASE_MODEL_MODULES"}
    declarations = [
        node for node in ast.parse(source).body
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) in names
    ]
    if len(declarations) != 2 or any(type(ast.literal_eval(node.value)) is not tuple for node in declarations):
        raise ValueError("unexpected database model lists")
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt\n"
    return (notice + "\n".join(map(ast.unparse, declarations)) + "\n").encode()


def management_declarations():
    """Keep the pinned table DTOs, SQL filters and CSV codecs independent of the DB driver."""
    ports = {}
    for module, digest in (("admin_api", ADMIN_DIGEST), ("csv_import", CSV_DIGEST)):
        path = f"gsuid_core/utils/database/{module}.py"
        source = _verified_source(REFERENCE, path, digest, base=CURRENT_BASE)
        parts = [f'"""GsCore {COMMIT}, {path}. GPL-3.0, see licenses/gsuid_core-COPYING.txt."""']
        for node in ast.parse(source).body:
            if isinstance(node, ast.ImportFrom) and node.module in {
                "gsuid_core.utils.database.base_models",
                "gsuid_core.utils.database.write_gate",
            }:
                continue
            name = getattr(node, "name", None)
            if name == "_collect_admin_models":
                _plugin_tables(node)
            elif name in {"iter_table_csv", "get_table_data", "create_record",
                          "update_record", "delete_record", "_commit_import"}:
                _managed_call(node)
            elif module == "admin_api" and isinstance(node, ast.AsyncFunctionDef):
                continue
            elif module == "csv_import" and name in {"_server_engine", "_commit_in_session"}:
                continue
            if not isinstance(node, ast.Expr):
                parts.append(ast.unparse(node))
        parts.append("import plugin_admin_data as _managed\nfrom gsuid_core.webconsole import _check")
        if module == "admin_api":
            parts.append("from gsuid_core.utils.database.base_models import _resolve_bind, async_maker, sqlite_read_semaphore")
        body = "\n\n".join(parts) + "\n"
        compile(body, path, "exec")
        ports[f"plugin_db_ports/{module}.py"] = body.encode("utf8")
    return ports


def _batch_settings(source, module, setting):
    """Use the current public module's setting at each native batch loop."""
    tree = ast.parse(source)
    default = next(n for n in tree.body if isinstance(n, ast.Assign)
                   and getattr(n.targets[0], "id", "") == setting)
    lines = source.splitlines(keepends=True)
    for loop in ast.walk(tree):
        if isinstance(loop, ast.For) and any(isinstance(n, ast.Name) and n.id == setting
                                             for n in ast.walk(loop.iter)):
            index = loop.lineno - 1
            lines[index] = (" " * loop.col_offset + f"from gsuid_core.utils.database.{module} import {setting}\n"
                            + lines[index])
    return "".join(lines), ast.unparse(default)


def verified_orm_models(reference=None):
    from sayu_build.database import database_ports

    source = _verified_source(REFERENCE, PATH, DIGEST, base=CURRENT_BASE)
    source, upsert_size = _batch_settings(source, "base_models", "_UPSERT_CHUNK")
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
        + upsert_size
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
    accounts, group_size = _batch_settings(accounts, "models", "_GROUP_COUNT_UPDATE_CHUNK")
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
        + group_size + "\n"
        + bind_fields
        + "\n\n"
        + "\n\n".join(declarations)
        + "\n"
    )
    budget_port = [
        f'"""SQLite driver cancellation from GsCore {COMMIT}. GPL-3.0."""',
        "import asyncio",
        "from collections.abc import Coroutine",
        "import aiosqlite",
        "from sqlalchemy.exc import OperationalError",
        "from sqlalchemy.ext.asyncio import AsyncSession",
        "from gsuid_core.logger import logger",
        "from gsuid_core.i18n import t as i18n_t",
    ]
    budget_names = {
        "_is_pool_timeout", "_is_transient_db_error",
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
        **management_declarations(),
        "plugin_db_ports/auth_models.py": private_console_models(),
        "plugin_db_ports/model_modules.py": startup_declarations(),
        "plugin_orm_models.py": body.encode("utf-8"),
        "plugin_account_models.py": account_models.encode("utf-8"),
        "plugin_db_ports/config_switch.py": _verified_source(reference, SWITCH_PATH, SWITCH_DIGEST).encode("utf-8"),
        "plugin_db_ports/write_gate.py": _verified_source(reference, GATE_PATH, GATE_DIGEST).encode("utf-8"),
        "plugin_db_budget.py": "\n\n".join(budget_port).encode("utf-8"),
    }
