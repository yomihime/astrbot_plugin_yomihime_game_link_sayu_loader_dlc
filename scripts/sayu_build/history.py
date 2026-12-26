"""Package the verified history interfaces and subscription routing logic."""

import ast
from textwrap import indent

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source

LICENSE = "# Genshin-bots/gsuid_core 167b37c9, GPL-3.0, see licenses/gsuid_core-COPYING.txt\n"
DIGESTS = {
    "global_val": "7b23605d7d320a671b16c303d88579c61239265c83b2b160ec76a392c2d8030f",
    "bot": "4b40ca5c4ea27bfde0a775ca9acff18aada6827596203fc0a17f41a353c95f84",
    "message_history/__init__": "6666befdf8769ceddff618d193e645cdf29958a0362cf8fde66ee857dc182e59",
    "message_history/link": "e4771f82a3ebcd7429f2770f0e7c0abe82849f8c68357399fb82cc3f18a29804",
    "message_history/segments": "d2a1164feee153419d1e4f069447042f6846376fa3bc88a91f0af3129fad29d9",
    "message_history/hub": "3b248cb2c167f9bb8a4ae1fcf63943bcff4e8282d2fce158358e39d66d7ccb44",
    "message_history/manager": "94119819f43a626c8e184963b7ed8fa2d334045943d2e0f743360e59c1790df2",
    "message_history/cache": "5ecfc01f38863032cdfcbed1f0993becee85982b2ee18440ea090e6ed62a28a4",
    "utils/image/image_tools": "9405871a158816e0873106508a6e3abeca192251b71d3a02f08eaf79a7a9158c",
    "ai_core/memory/privacy": "576b409b791b3c9f053ee10a5c5adf099f9ae962e2cdd1188895aebccb12b0c1",
    "handler": "462c096168d9e51b79b10380f21f0349f6e7adae0045ea155e31b63c76a0827f",
    "utils/database/models": "4cbcd3da0c1f5d97e2647f3a47aa364d83b9e6711ad33c48fe79158e91a5bf11",
    "utils/database/global_val_models": "34548e1cfd7a0f0047978f44a8305d05e5abd15393cf03b4150c639332d68a29",
}


def source(name):
    return verified_source(REFERENCE, f"gsuid_core/{name}.py", DIGESTS[name], commit=COMMIT).decode()


def declarations(name, keys):
    tree = ast.parse(source(name))
    result = []
    for node in tree.body:
        name = getattr(node, "name", None)
        if isinstance(node, ast.Assign):
            name = getattr(node.targets[0], "id", "")
        if name in keys:
            result.append(ast.unparse(node))
    if len(result) != len(keys):
        raise ValueError("incomplete history declaration set")
    return "\n\n".join(result)


def history_manager():
    src = source("message_history/manager")
    tree = ast.parse(src)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "HistoryManager")
    methods = {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}
    add = methods["add_message"]
    cache = next(n for n in add.body if isinstance(n, ast.Try) and
                 getattr(n.body[0], "module", "") == "gsuid_core.message_history.cache")
    # Queue only the payload, never the mutable event or a delivery grant.
    add.body[add.body.index(cache)] = ast.parse(
        "_store.cache.record(storage_event, record, segments)"
    ).body[0]
    clear = methods["clear_history"]
    index = next(i for i, n in enumerate(clear.body)
                 if getattr(n, "module", "") == "gsuid_core.ai_core.inbox.scheduler")
    assert isinstance(clear.body[index + 1], ast.If)
    del clear.body[index:index+2]
    search = methods["search_recent_for_cognition"]
    imp = next(n for n in search.body if getattr(n, "module", "") == "gsuid_core.ai_core.memory.privacy")
    search.body.remove(imp)
    end = tree.body.index(cls)
    return (ast.unparse(ast.Module(body=tree.body[:end+1], type_ignores=[])) +
            "\nfrom typing import Sequence\n" +
            declarations("ai_core/memory/privacy", {"filter_records_for_user", "_record_relates_with_index"}) +
            "\ndef get_history_manager():\n    return _store.manager\n")


def subscription():
    tree = ast.parse(source("utils/database/models"))
    model = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Subscribe")
    method = next(n for n in model.body if getattr(n, "name", "") == "send")
    # The host grant, not a copy of the entire native socket registry, supplies
    # the only admissible candidates. Select and persist exactly as in 0.12.6.
    method.args.kwonlyargs.append(ast.arg(arg="active_bots"))
    method.args.kw_defaults.append(None)
    # Authorize the resolved identity before mutating the subscription.
    writeback, = (n for n in method.body if isinstance(n, ast.If) and 'matched_ws' in ast.unparse(n.test)
                  and any(isinstance(child, ast.Await) for child in ast.walk(n)))
    method.body.remove(writeback)
    selected = next(i for i, n in enumerate(method.body) if isinstance(n, ast.Assign)
                    and getattr(n.targets[0], "id", None) == "BOT")
    method.body[selected+1:selected+1] = [
        ast.parse("BOT.authorize(eff_bot_id, eff_self_id)").body[0], writeback
    ]
    body = ast.unparse(method)
    if body.count("gss.active_bot") != 2:
        raise ValueError("unexpected subscription transport")
    return """from __future__ import annotations
from gsuid_core.models import Event, Message
from gsuid_core.bot import Bot
from gsuid_core.i18n import t
from gsuid_core.logger import logger
""" + body.replace("gss.active_bot", "active_bots")


def outbound_history():
    """Extract only the reply-to-history conversion, never the native sender."""
    cls, = [n for n in ast.parse(source("bot")).body if isinstance(n, ast.ClassDef) and n.name == "_Bot"]
    send, = [n for n in cls.body if getattr(n, "name", None) == "target_send"]
    prepare, = [n for n in send.body if isinstance(n, ast.Try)
                and ast.unparse(n.body[0]) == "_hist_bot_id = bot_id"]
    commit, = [n for n in send.body if isinstance(n, ast.If) and ast.unparse(n.test) == "_hist_pending is not None"]
    write = commit.body[0].body
    last = next(i for i, node in enumerate(write) if isinstance(node, ast.Assign)
                and ast.unparse(node.targets[0]) == "_record")
    commit.body = write[:last + 1]
    body = ast.unparse(ast.Module(body=[*prepare.body, commit], type_ignores=[]))
    if "await " in body or "_record = get_history_manager().add_message(" not in body:
        raise ValueError("unexpected native history operation")
    return """from __future__ import annotations
from gsuid_core.models import Event, Message, format_node_preview, normalize_node_items
from gsuid_core.message_history import get_history_manager, node_items_to_history, register_node_media
from gsuid_core.message_history.inbound import normalize_image_for_history
from gsuid_core.ai_core.command_aside.capture import current_command_key
from gsuid_core.ai_core.outbound import get_outbound_image_label

def record_reply(connection_id, message, target_type, target_id, bot_id, bot_self_id, sender_id, _message, extra_metadata):
    _hist_pending = None
""" + indent(body.replace("self.bot_id", "connection_id"), "    ")


def message_cache():
    """Use native records, pagination, retention and aggregates with the worker's own queue."""
    tree = ast.parse(source("message_history/cache"))
    start = next(i for i, n in enumerate(tree.body) if getattr(n, "name", "") == "CoreMessageCache")
    end = next(i for i, n in enumerate(tree.body) if getattr(n, "name", "") == "cache_enabled")
    tables = tree.body[start:end]
    for node in tables:
        if isinstance(node, ast.ClassDef):
            node.bases = [ast.Name(id="_CacheModel", ctx=ast.Load())]
    # SQLite reports no database to the authorizer for COUNT(*) and rowid.
    # Count the non-null session column to keep the main-schema check intact.
    counter, = (n for n in tables[0].body if getattr(n, "name", "") == "count_all")
    count, = (n for n in ast.walk(counter) if isinstance(n, ast.Call) and ast.unparse(n) == "func.count()")
    count.args.append(ast.parse("col(cls.session_id)", mode="eval").body)
    code = tree.body[:start] + ast.parse("""
from port_errors import Unsupported
from sqlalchemy.orm import registry
class _CacheModel(SQLModel, registry=registry()):
    pass
""").body + tables + [tree.body[end]]
    operations = {"payload_from_record", "purge_expired", "query_messages", "query_session_stats",
                  "fetch_latest_rows", "cache_size"}
    for node in tree.body:
        if getattr(node, "name", "") in operations:
            operations.remove(node.name)
            # Preserve native DB error results, but a denied grant must not be
            # misrepresented as an empty page or a successful cleanup.
            for statement in ast.walk(node):
                if isinstance(statement, ast.Try):
                    statement.handlers.insert(0, ast.ExceptHandler(
                        type=ast.Name(id="Unsupported", ctx=ast.Load()), body=[ast.Raise()]))
            code.append(node)
    if operations:
        raise ValueError("missing history cache operations")
    return ast.unparse(ast.Module(body=code, type_ignores=[]))


def traffic_models():
    """Each generation has its own metadata, never part of an account schema."""
    tree = ast.parse(source("utils/database/global_val_models"))
    models = [node for node in tree.body if isinstance(node, ast.ClassDef)
              and any(getattr(base, "id", None) == "BaseIDModel" for base in node.bases)]
    if [node.name for node in models] != ["CoreTraffic", "CoreDataSummary", "CoreDataAnalysis"]:
        raise ValueError("unexpected statistics schema")
    index = tree.body.index(models[0])
    tree.body[index:index] = ast.parse("""
from sqlalchemy.orm import registry
class _TrafficModel(BaseIDModel, registry=registry()):
    pass
""").body
    for model in models:
        model.bases = [ast.Name(id="_TrafficModel", ctx=ast.Load())]
    return ast.unparse(tree)


def traffic_state():
    """Bind the pinned counter algorithms to private state instead of process globals."""
    class Localize(ast.NodeTransformer):
        def visit_Global(self, node):
            return ast.Nonlocal(names=node.names)

    tree = ast.parse(source("global_val"))
    static, state, exports = [], [], []
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "gsuid_core.data_store":
            continue
        if isinstance(node, ast.Assign) and node.targets[0].id == "global_val_path":
            continue
        if isinstance(node, ast.AnnAssign) and node.target.id != "platform_val":
            name = node.target.id
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            name = node.name
        else:
            static.append(ast.unparse(node))
            continue
        if not name.startswith("_"):
            exports.append(f"{name}={name}")
        state.append(ast.unparse(Localize().visit(node)))
    state.append("return SimpleNamespace(" + ", ".join(exports) + ")")
    return ("from types import SimpleNamespace\n" + "\n".join(static)
            + "\n\ndef new_state():\n" + indent("\n".join(state), "    "))


def verified_history():
    hub = source("message_history/hub").split("_hub: Optional[HistoryHub] = None")[0]
    inbound = """from __future__ import annotations
from gsuid_core.models import Event, Message, format_node_preview
from gsuid_core.message_history import (get_history_manager, node_items_to_history,
                                        segments_from_event, segments_preview)
""" + declarations("utils/image/image_tools", {"normalize_image_for_history"}) + "\n\n" + declarations(
        "handler", {"_sender_snapshot", "_RICH_SEGMENT_TYPES", "_norm_node_media_key",
                    "_reuse_quoted_node_media_ids", "_record_inbound_history"}
    )
    files = {
        "history_ports/message_history/" + name + ".py": source("message_history/" + name)
        for name in ("__init__", "segments", "link")
    }
    files.update({
        "history_ports/message_history/hub.py": hub + "def get_history_hub():\n    return _store.hub\n",
        "history_ports/message_history/manager.py": history_manager(),
        "history_ports/message_history/cache.py": message_cache(),
        "history_ports/message_history/inbound.py": inbound,
        "history_ports/message_history/outbound.py": outbound_history(),
        "plugin_db_ports/global_val_models.py": traffic_models(),
        "history_ports/message_history/statistics.py": traffic_state(),
        "history_ports/message_history/traffic.py": """from __future__ import annotations
from gsuid_core.global_val import get_platform_val, mark_command_dirty
from gsuid_core.utils.database.global_val_models import DataType
from gsuid_core.models import Event
from gsuid_core.trigger import Trigger
""" + declarations("handler", {"count_data"}),
        "plugin_subscription_send.py": subscription(),
    })
    for name, body in files.items():
        compile(body, name, "exec")
    return {name: (LICENSE + body + "\n").encode() for name, body in files.items()}
