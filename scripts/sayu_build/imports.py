"""Derive public re-exports from unconditional imports in the pinned API modules."""

import ast
import hashlib
from importlib.util import resolve_name

from sayu_build.reference import REFERENCE


# These modules are assembled in memory during worker startup.
EAGER = """
    app_life aps bot config data_store global_val handler logger server sv trigger segment
    message_history.cache utils.database.bind
    models message_models load_template subscribe gs_logger pool meta_plugins
    help.draw_new_plugin_help help.draw_plugin_help plugin_registry.registry
    plugin_registry.source utils.api.minigg.exception utils.api.minigg.request
    utils.api.mys.base_request utils.api.mys.pass_request utils.backup.backup_core
    utils.backup.backup_files utils.boardcast.models utils.boardcast.send_msg utils.cache
    utils.cookie_manager.qrlogin utils.database.models utils.database.startup
    utils.database.base_models utils.database.api utils.download_resource.download_core
    utils.download_resource.download_file utils.download_resource.download_image
    utils.image.convert utils.image.utils utils.image.image_tools utils.plugins_config.gs_config
""".split()

# Keep on-demand modules lazy. Importing a utility must not eagerly activate
# a web server, a database, or an optional model backend.
LAZY = {
    "http_trace_archive": "lifecycle_ports/http_trace_archive.py",
    "http_trace_middleware": "lifecycle_ports/http_trace_middleware.py",
    "security_manager": "plugin_local_ports/security_manager.py",
    "status.get_hw": "status_ports/get_hw.py",
    "trace_archive": "lifecycle_ports/trace_archive.py",
    "utils.api.akashadata.request": "plugin_public_ports/akashadata/request.py",
    "utils.api.ambr.request": "plugin_public_ports/ambr/request.py",
    "utils.cookie_manager.add_ck": "plugin_cookie_manager/add_ck.py",
    "utils.cookie_manager.add_fp": "plugin_cookie_manager/add_fp.py",
    "utils.database.csv_import": "plugin_db_ports/csv_import.py",
    "utils.image.mys.bbs": "plugin_public_ports/bbs/bbs.py",
    "utils.playwright_autofix": "plugin_utils/playwright_autofix.py",
    "utils.plugins_update.git_update": "plugin_utils/plugins_update/git_update.py",
    "utils.plugins_update.reload_plugin": "plugin_utils/plugins_update/reload_plugin.py",
    "utils.upload.s3": "plugin_upload/s3.py",
    "utils.upload.smms": "plugin_upload/smms.py",
}

# Link unconditionally imported value types and utility modules. Engine
# factories, live clients, filesystem/process operations and application
# instances must still go through the corresponding host port.
VALUE_MODULES = frozenset("""
    typing pathlib PIL io enum collections.abc dataclasses datetime abc base64
    collections contextlib copy functools itertools msgspec pprint string types
    uuid weakref typing_extensions starlette.types starlette.websockets sqlalchemy.exc
    sqlmodel packaging.requirements http.cookies urllib.parse aiohttp.client_exceptions
    sqlalchemy.schema sqlalchemy.sql.expression sqlalchemy.sql.elements sqlalchemy.orm.attributes
    sqlmodel.main starlette.datastructures starlette.middleware.gzip apscheduler.job
    fastapi bs4 _thread
""".split())
VALUE_MEMBERS = {
    "colorama": {"Fore", "Style"},
    "sqlalchemy": {"MetaData", "Table", "Column", "text", "inspect", "exc"},
    "sqlalchemy.engine": {"CursorResult", "make_url"},
    "sqlalchemy.ext.asyncio": {"AsyncSession"},
}
MODULE_ALIASES = frozenset("""
    asyncio contextlib contextvars io re json uuid datetime time copy random
    base64 zlib hashlib functools csv math ipaddress textwrap mimetypes msgspec
""".split())
SOURCE_SHA256 = "35ebd23fbcc4b40c1ba6553d47391e1d31899ee55993b2b31d701beb6548c595"


def _imports(target, source):
    for node in ast.parse(source).body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                key = alias.asname or alias.name
                if alias.name in MODULE_ALIASES and not key.startswith("_"):
                    yield key, (alias.name, None)
            continue
        if not isinstance(node, ast.ImportFrom) or not node.module:
            continue
        name = resolve_name("." * node.level + node.module, target.rpartition(".")[0])
        if name.startswith(("gsuid_core.webconsole.", "gsuid_core.buildin_plugins.")):
            continue
        for alias in node.names:
            key = alias.asname or alias.name
            if key.startswith("_") or key == "*" or target == name:
                continue
            if not (name in VALUE_MODULES or name.startswith("gsuid_core.")
                    or alias.name in VALUE_MEMBERS.get(name, ())):
                continue
            yield key, (name, alias.name)


def declarations():
    fingerprint = hashlib.sha256()
    table = {}
    for suffix in sorted([*EAGER, *LAZY]):
        target = "gsuid_core." + suffix
        path = target.replace(".", "/") + ".py"
        source = (REFERENCE / path).read_bytes().replace(b"\r\n", b"\n")
        fingerprint.update(path.encode() + b"\0" + hashlib.sha256(source).digest())
        table[target] = dict(_imports(target, source))
    return fingerprint.hexdigest(), table


def verified_exports():
    fingerprint, table = declarations()
    if fingerprint != SOURCE_SHA256:
        raise ValueError("native re-export declarations changed")
    return table


def add_imports(files):
    table = verified_exports()
    files["sayu_api/imports.py"] = f"IMPORTS = {table!r}\n".encode()
    for file in LAZY.values():
        files[file] += (
            b"\nfrom sayu_api.exports import bind_imports as _link_imports\n"
            b"_link_imports(globals())\n"
        )
