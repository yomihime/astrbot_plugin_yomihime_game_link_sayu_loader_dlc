"""Restrict timeline tools and memory maintenance to the current private partition."""

from plugin_ai.cognition import check_scope
from plugin_ai.store import owner
from port_errors import Unsupported


def require_scope(key, user_id=None):
    if type(key) is not str or not key.strip() or key.endswith(":"):
        raise Unsupported("memory requires an exact nonempty scope")
    check_scope(key, user_id)


def require_scopes(keys):
    for key in keys or ():
        require_scope(key)


def group_keys(group_id, keys):
    # A LIKE prefix would also match longer IDs, or '_' and '%' wildcards.
    # The private model never grants authority over somebody else's records.
    group = "group:" + group_id
    require_scope(group)
    allowed = {group, f"user_in_group:{owner().actor}@{group_id}"}
    return [key for key in keys if key in allowed]
