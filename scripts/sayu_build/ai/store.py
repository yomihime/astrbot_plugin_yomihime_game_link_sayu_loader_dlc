"""Verified AI storage algorithms without the executor, scheduler or host database."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


DIGESTS = {
    "state_store/__init__.py": "7aadc2d43fabd7cc83d0dc5a906248ca853a92f1488119aa637f6d1ddea185f9",
    "state_store/models.py": "71d1d0a2abc789b5723d4c7756613551d16c545f17c709e2ac4fb3fd3282b2e2",
    "state_store/store.py": "fe5338364c3465278b20b2349268e21fb9f8a13ed75d6eb44cd7e21f5cb1292a",
    "state_store/tools.py": "0f8f77a2d2a5444f18ded7b3231243b943ea0066774886212bbb62d896597096",
    "state_store/record_tools.py": "07bdbb51c4c5e8242d035825886224454ff8d914454110685e1510a90c6b890d",
    "scheduled_task/models.py": "6d483724222d121b31a2218c556d692ed2a64ec7b9b4284c4e5c6389dec66f52",
    "statistics/__init__.py": "d62fbfdf9e6a2fa597b30e1495bb302ee458b2f9f8246215d12efcbf75982fb4",
    "statistics/models.py": "6e2e47367396449dce2d001607a15c69d229f04958f4ae81382b926e20b8ed03",
    "statistics/manager.py": "0d21d4420b8278dec0264cf6edde468dfa87b086fe0303f7c010493af77551dd",
    "statistics/error_events.py": "628b8d660eff9f6cd7992fa2970766b86b179a2fb3e338c017344cd856342f44",
    "statistics/dataclass_models.py": "4631e216349e2c58bcf407239f0081954c586cc30887b87a1831020a17cba544",
    "statistics/price.py": "9e22072c1f5a0218a07dcab36fbf2cc2fd480cb23afcfd61438764a9be8079b4",
}


def source(name):
    return verified_source(REFERENCE, "gsuid_core/ai_core/" + name, DIGESTS[name], commit=COMMIT)


def _models(tree, partition, base, *, private_name="_PrivateModel"):
    models = [n for n in tree.body if isinstance(n, ast.ClassDef) and any(
        getattr(parent, "id", "") == base for parent in n.bases
    )]
    index = tree.body.index(models[0])
    tree.body[index:index] = ast.parse(f"""
from sqlalchemy.orm import registry as _registry
from plugin_ai.store import register_models as _register
class {private_name}({base}, registry=_registry()):
    pass
""").body
    for model in models:
        model.bases = [ast.Name(private_name, ast.Load())]
    names = ", ".join(model.name for model in models)
    tree.body.extend(ast.parse(f"_register({partition!r}, {names})").body)


def _state(tree):
    # Load tool decorators only when the plugin actually asks for a tool.
    imports = {alias.name: node.module for node in tree.body if isinstance(node, ast.ImportFrom)
               for alias in node.names}
    tree.body = [tree.body[-1]] + ast.parse(f"""
from importlib import import_module as _import
from gsuid_core.ai_core import check_active as _check
_sources = {imports!r}
def __getattr__(name):
    _check()
    if name not in _sources:
        raise AttributeError(name)
    value = getattr(_import("." + _sources[name], __name__), name)
    globals()[name] = value
    return value
""").body


def _store(tree):
    for node in tree.body:
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        if node.name == "_ensure_table":
            node.body = ast.parse("_check()").body
            continue
        node.body = [n for n in node.body if not (isinstance(n, ast.ImportFrom)
                     and n.module.startswith("gsuid_core.utils.database."))]
        for item in ast.walk(node):
            if not isinstance(item, ast.AsyncWith):
                continue
            if not any(ast.unparse(i.context_expr) == "async_maker()" for i in item.items):
                continue
            write = len(item.items) == 2
            op = f"_session(AIPersistentState, write={write}, expire={node.name == '_fetch'})"
            item.items = [ast.withitem(ast.parse(op, mode="eval").body, ast.Name("session", ast.Store()))]
        if node.name == "_fetch":
            # Expired values are invisible even on a read-only grant.
            expired, = [n for n in ast.walk(node) if isinstance(n, ast.If) and "expire_at" in ast.unparse(n.test)]
            cleanup = expired.body[0]
            expired.body = [ast.If(ast.parse("_can_write(_owner())", mode="eval").body, cleanup.body + [expired.body[1]], []),
                            expired.body[-1]]
    tree.body.extend(ast.parse("""
from gsuid_core.ai_core import check_active as _check
from plugin_ai.store import state_session as _session, owner as _owner, can_write as _can_write
""").body)


def _tools(tree):
    # The optional post-write cognition index is a separate AI service.
    # Never forward a committed private record to it.
    tree.body = [n for n in tree.body if getattr(n, "module", "") != "pydantic_ai"
                 and getattr(n, "name", "") != "_remember_record"]
    tree.body[:0] = ast.parse("""
from __future__ import annotations
from gsuid_core.ai_core import check_active as _check
from plugin_ai.store import check_tool_context as _context
try:
    from pydantic_ai import RunContext
except ModuleNotFoundError as exc:
    if exc.name != "pydantic_ai":
        raise
""").body
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef):
            node.body = [part for part in node.body if not (
                isinstance(part, ast.Expr) and isinstance(part.value, ast.Await)
                and getattr(part.value.value.func, "id", "") == "_remember_record"
            )]
            write = node.name not in {"state_list", "state_get", "record_list", "record_get", "record_summary"}
            offset = int(ast.get_docstring(node) is not None)
            node.body[offset:offset] = ast.parse(f"_check()\n_context(ctx, write={write})").body


def _manager(tree):
    # Do not register periodic jobs, access an external budget or persist
    # arbitrary error text. Retain the actual aggregate counters and queries.
    stop = next(i for i, node in enumerate(tree.body) if getattr(node, "name", "") == "flush_ai_statistics_and_budget")
    tree.body = [n for n in tree.body[:stop] if getattr(n, "module", "") != "gsuid_core.aps"]
    tree.body[:0] = ast.parse("""
from gsuid_core.ai_core import check_active as _check
from plugin_ai.store import owner as _owner, scoped_statistics as _scope
from port_errors import Unsupported as _Unsupported
""").body
    cls, = [n for n in tree.body if getattr(n, "name", "") == "StatisticsManager"]
    cls.decorator_list.append(ast.Name("_scope", ast.Load()))
    for method in cls.body:
        if getattr(method, "name", "") == "record_error":
            # Validate before incrementing the in-memory counter, too.
            method.body[1:1] = ast.parse("""
from plugin_ai.files import error_day
error_day(self._today)
""").body
        if isinstance(method, ast.AsyncFunctionDef) and not method.name.startswith("_"):
            offset = int(ast.get_docstring(method) is not None)
            write = method.name.startswith("persist_")
            method.body[offset:offset] = ast.parse(f"_check()\n_owner(write={write})").body
    for node in ast.walk(tree):
        # Keep every SQLAlchemy operation on the authorized task.
        if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Await)
                and isinstance(node.value.value, ast.Call)
                and ast.unparse(node.value.value.func) == "asyncio.gather"):
            node.value = ast.Tuple([ast.Await(arg) for arg in node.value.value.args], ast.Load())
        if isinstance(node, ast.Try) and any(ast.unparse(h.type) == "Exception" for h in node.handlers if h.type):
            node.handlers.insert(0, ast.ExceptHandler(ast.Name("_Unsupported", ast.Load()), None, [ast.Raise()]))


def _price(tree):
    # Supplemental prices are shipped in the pinned file. Leave the optional
    # genai_prices catalog to the plugin's environment when it is available.
    tree.body = [n for n in tree.body if getattr(n, "module", "") != "genai_prices"]
    calc, = [n for n in tree.body if getattr(n, "name", "") == "calculate_model_cost"]
    usage, = [n for n in calc.body if isinstance(n, ast.Assign)]
    calc.body.remove(usage)
    loop, = [n for n in calc.body if isinstance(n, ast.For)]
    loop.body[-1:-1] = ast.parse("""
try:
    from genai_prices import Usage, calc_price
except ModuleNotFoundError as exc:
    if exc.name != "genai_prices":
        raise
    continue
""").body + [usage]


def _error_events(tree):
    from sayu_build.ai.package import _guarded

    methods = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    tree.body.extend(ast.parse("from plugin_ai.files import error_day as _day, error_folder as _folder").body)
    methods["events_dir"].body = ast.parse("location = _folder()\nreturn location.checked(location.path)").body
    append = methods["append_error_event"]
    assign = next(n for n in append.body if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "path")
    append.body.remove(assign)
    append.body.insert(0, ast.parse("path = _day(day)").body[0])
    loop = next(n for n in methods["read_error_events"].body if isinstance(n, ast.For))
    loop.body[:0] = ast.parse("_folder().checked(path)").body
    return ast.parse(_guarded(ast.unparse(tree), "statistics/error_events.py"))


def add_store_api(files):
    for name in DIGESTS:
        tree = ast.parse(source(name))
        if name == "state_store/__init__.py":
            _state(tree)
        elif name == "state_store/models.py":
            _models(tree, "ai-state", "SQLModel")
        elif name == "state_store/store.py":
            _store(tree)
        elif name in {"state_store/tools.py", "state_store/record_tools.py"}:
            _tools(tree)
        elif name == "scheduled_task/models.py":
            _models(tree, "ai-task", "BaseBotIDModel")
        elif name == "statistics/models.py":
            _models(tree, "ai-statistics", "BaseIDModel")
        elif name == "statistics/manager.py":
            _manager(tree)
        elif name == "statistics/error_events.py":
            tree = _error_events(tree)
        elif name == "statistics/price.py":
            _price(tree)
        code = ast.unparse(tree)
        compile(code, name, "exec")
        target = "plugin_ai_resources/" + name
        files[target.rpartition("/")[0] + "/"] = b""
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        files[target] = (notice + code).encode("utf8")
