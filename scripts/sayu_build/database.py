"""Extract the pinned public registry and metadata. Loader owns all physical sessions."""

import ast

from sayu_build.reference import COMMIT

NOTICE = f'# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt\n'


def _module(nodes, name):
    body = NOTICE + "\n\n".join(ast.unparse(node) for node in nodes) + "\n"
    compile(body, name, "exec")
    return body.encode()


def _bind(source):
    # Do not package the native engine, core driver, test overrides or native
    # server globals. Keep actual signatures, registry, DSN checks and metaclass.
    tree = ast.parse(source)
    names = {
        "_validate_sqlite_path_exclusive", "_resolve_sqlite_path_from_dsn",
        "_sqlite_dsn_matches", "_ensure_backup_hint", "_caller_module_name",
        "register_plugin_database", "unregister_plugin_database", "get_database_bind",
        "iter_database_binds", "iter_live_sqlite_paths", "is_registered_live_sqlite",
        "is_registered_live_sqlite_sidecar", "register_live_sqlite_path", "unregister_live_sqlite_path",
    }
    result = []
    for node in tree.body:
        if getattr(node, "name", "") == "run_migration_statements":
            node.name = "_execute_migrations"
            result.append(node)
            result.extend(ast.parse(
                "async def run_migration_statements(maker, statements):\n"
                "    await _scope.run_migration_statements(maker, statements)"
            ).body)
            break
        if not isinstance(node, ast.Expr):
            result.append(node)
    result.extend(ast.parse("from plugin_database import ScopedDatabase").body)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "DatabaseBind")
    cls.bases = [ast.Name(id="ScopedDatabase", ctx=ast.Load())]
    cls.body = [
        n for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name not in {"override_for_test", "async_maker"}
    ]
    result.append(cls)
    result.extend(ast.parse("_PLUGIN_BINDS = {}\n_AUX_LIVE_SQLITE_PATHS = {}").body)
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or node.name not in names:
            continue
        names.remove(node.name)
        if node.name == "register_plugin_database":
            # Preserve the immediate caller for native owner_module detection.
            pos = next(i for i, stmt in enumerate(node.body)
                       if isinstance(stmt, ast.Assign) and stmt.targets[0].id == "caller_mod")
            node.body.insert(pos, ast.parse("_scope.registration(resolved_path, clean_dsn)").body[0])
        if node.name == "register_live_sqlite_path":
            node.body.insert(-1, ast.parse("_scope.auxiliary(db_path)").body[0])
        if node.name == "unregister_plugin_database":
            node.body.insert(1, ast.parse("_scope.unregister(name)").body[0])
        if node.name == "unregister_live_sqlite_path":
            node.body.insert(1, ast.parse("_scope.lifecycle()").body[0])
        result.append(node)
    if names:
        raise ValueError("incomplete pinned database registry")
    return _module(result, "bind.py")


def database_ports(read):
    bind = read("gsuid_core/utils/database/bind.py",
                "10ee31f56ce6e070d66b798468e956cf81b08add37c53b89cb1b305be177dc59")
    api = read("gsuid_core/utils/database/__init__.py",
               "4ddbffe6224fab2c259e91c763fe27e3d827b59e67fa29de3dcd03e86e5991ac")
    paths = read("gsuid_core/utils/path_safety.py",
                 "7d8c6ed26db7c54cfe6f979970667ac1f9c77e43fa2a2e29d06464c274d5b93a")
    hints = read("gsuid_core/utils/backup/hints.py",
                 "97de26b72b2aeae84b34b9c69dfa83ae87d157a800808c9e806ea6952ea27476")
    core = read("gsuid_core/utils/backup/backup_core.py",
                "d74be5928383823b81208469ac77a2db6b60252fa2aab4c9b03f918ba7e51118")
    # Logical path selection only. The native snapshot/export driver must never
    # traverse a worker's split owner stores.
    backup = ast.parse("""
import re
from pathlib import Path
from typing import List, Optional
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.data_store import gs_data_path
from gsuid_core.utils.path_safety import PathEscapeError, confine_to_root
from gsuid_core.utils.plugins_config.models import GsListStrConfig
from gsuid_core.utils.plugins_config.gs_config import backup_config
""").body
    backup.extend(node for node in ast.parse(core).body if isinstance(node, ast.FunctionDef)
                  and node.name in {"resolve_backup_src", "backup_dir_covers_path"})
    return {
        "plugin_db_ports/bind.py": _bind(bind),
        "plugin_db_ports/exports.py": _module([ast.parse(api).body[-1]], "exports.py"),
        "plugin_backup_ports/hints.py": (NOTICE + hints).encode(),
        "plugin_backup_ports/backup_core.py": _module(backup, "backup_core.py"),
        "plugin_utils/path_safety.py": (NOTICE + paths).encode(),
    }
