"""Package the verified in-memory history interface and subscription routing logic."""

import ast

from current_reference import COMMIT, REFERENCE
from sign_assets import verified_source

LICENSE = "# Genshin-bots/gsuid_core 66095097, GPL-3.0, see licenses/gsuid_core-COPYING.txt\n"
DIGESTS = {
    "message_history/__init__": "77bdbd1129c79342bc20806c4b0246d0ac79f19a89b2715d6ebc93094982f697",
    "message_history/link": "e4771f82a3ebcd7429f2770f0e7c0abe82849f8c68357399fb82cc3f18a29804",
    "message_history/segments": "d2a1164feee153419d1e4f069447042f6846376fa3bc88a91f0af3129fad29d9",
    "message_history/hub": "3b248cb2c167f9bb8a4ae1fcf63943bcff4e8282d2fce158358e39d66d7ccb44",
    "message_history/manager": "690b7e68c4d2d00741725d5a75e1fc90b53dbcc6beaafcbdffad833b77ebecf3",
    "utils/image/image_tools": "482b90c61ba786af5b31adf4e4de6f361aeebd88ab04db6ab3c90d53af90812b",
    "ai_core/memory/privacy": "692f6a993a90baf889f0083c63eed774ea2d4ae6953d6d7528914c57202b79d7",
    "handler": "e0b4b44acc589fcc2d98b26cdf21704df6c527c7e0e966a55b65344cd6f5bbcb",
    "utils/database/models": "4cbcd3da0c1f5d97e2647f3a47aa364d83b9e6711ad33c48fe79158e91a5bf11",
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
    # No disk history writer or AI inbox in a worker. The public memory index,
    # links, rolling eviction, event hub, and user-level search stay intact.
    src = source("message_history/manager")
    tree = ast.parse(src)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "HistoryManager")
    methods = {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}
    add = methods["add_message"]
    cache = next(n for n in add.body if isinstance(n, ast.Try) and
                 getattr(n.body[0], "module", "") == "gsuid_core.message_history.cache")
    add.body.remove(cache)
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
    # the only admissible candidates. Select and persist exactly as in 0.12.5.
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


def verified_history():
    hub = source("message_history/hub").split("_hub: Optional[HistoryHub] = None")[0]
    inbound = """from __future__ import annotations
from gsuid_core.models import Event, Message, format_node_preview
from gsuid_core.message_history import (get_history_manager, node_items_to_history,
                                        segments_from_event, segments_preview)
""" + declarations("utils/image/image_tools", {"normalize_image_for_history"}) + "\n\n" + declarations(
        "handler", {"_sender_snapshot", "_RICH_SEGMENT_TYPES", "_record_inbound_history"}
    )
    files = {
        "history_ports/message_history/" + name + ".py": source("message_history/" + name)
        for name in ("__init__", "segments", "link")
    }
    files.update({
        "history_ports/message_history/hub.py": hub + "def get_history_hub():\n    return _store.hub\n",
        "history_ports/message_history/manager.py": history_manager(),
        "history_ports/message_history/inbound.py": inbound,
        "plugin_subscription_send.py": subscription(),
    })
    for name, body in files.items():
        compile(body, name, "exec")
    return {name: (LICENSE + body + "\n").encode() for name, body in files.items()}
