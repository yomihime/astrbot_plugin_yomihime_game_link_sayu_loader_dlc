"""Build observation, pending memory views and explicit backend boundaries."""

import ast

DIGESTS = {
    "memory/retrieval/lexical_query.py": "2768c9d3815b29886db7b8197f0e831fd2a0d4421745d0da7c29cd64a3c7be79",
    "memory/retrieval/event_time.py": "6677fcc78155c466bc05c7f05307c5d99f7112c9b8dd34791855ab8fe4a3ebf5",
    "persona_reset/guard.py": "d134c36cf801e3af6729af91647b750450d33c41dd74e5e157274a7dce7d6d83",
    "peer_bot.py": "068fdff86fab9f87edf46b90dc6436ee1d75b39d9027572b53d7206163437ad4",
    "memory/startup.py": "97529380113723a343c77fc2d23f6abe4002323afaa045161741bd4e5b0c446b",
}


def observer(data, declarations):
    # All mutable observer state follows the history delivery partition, even
    # when a plugin holds a callback imported before that delivery.
    tree = ast.parse(declarations(data, """from __future__ import annotations
import re, queue as sync_queue
from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Optional, Sequence
from collections import deque
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from ..persona_reset.guard import is_scope_frozen
from .retrieval.types import Episode
from plugin_ai.memory import Observations
from .. import check_active as _active
_observations = Observations(_active)
""", """
_TIMESTAMP_STRPTIME_FORMATS _PAREN_WEEKDAY_RE parse_iso_or_unix_timestamp ObservationRecord
_ASSISTANT_PREFIX _REPEAT_WINDOW _COMMAND_ECHO_RE _INJECTION_RE _USER_COMMAND_RE
_is_repeat _looks_like_command _is_known_bot_speaker _is_system_or_error_echo is_external_bot_speaker
is_ai_list_allowed _gate observe get_observation_queue snapshot_pending_records
format_pending_line pending_episodes_for_scopes
"""))
    class Partition(ast.NodeTransformer):
        def visit_Name(self, node):
            if node.id in {"_observation_queue", "_KNOWN_BOT_SELF_IDS", "_recent_contents"}:
                return ast.parse(f"_observations.current().{node.id}", mode="eval").body
            return node

    return ast.unparse(Partition().visit(tree)).encode()


def build(name, data, declarations):
    if name == "memory/observer.py":
        return observer(data, declarations)
    if name == "memory/startup.py":
        return declarations(data, """from __future__ import annotations
from gsuid_core.i18n import t
from gsuid_core.logger import logger
""", "_ingestion_worker get_ingestion_worker is_ingestion_worker_ready peek_ingestion_buffers")
    return data
