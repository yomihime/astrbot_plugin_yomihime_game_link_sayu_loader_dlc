"""File capabilities for a single caller's image library and staging area."""

from functools import wraps
from pathlib import Path
from types import SimpleNamespace

from plugin_ai.files import PrivateFolder
from plugin_ai.meme_store import checked_fields
from plugin_ai.store import owner
from plugin_settings import _check_write
from port_errors import Unsupported


def folder(area="memes", *, write=False):
    from gsuid_core.ai_core import check_active
    from gsuid_core.data_store import AI_CORE_PATH

    check_active()
    if write:
        _check_write()
    if area not in {"memes", "persona_repos"}:
        raise Unsupported("unknown image library")
    region = PrivateFolder(AI_CORE_PATH, area, owner(write=write))
    region.checked(region.path)
    return region


def join(root, name):
    from gsuid_core.utils.path_safety import safe_join

    region = folder()
    root = region.checked(root)
    path = safe_join(root, name)
    # safe_join resolves links. Check the lexical path as well.
    if region.checked(root / name.replace("\\", "/")) != path:
        raise Unsupported("linked image paths are unavailable")
    return region.checked(path)


def checked_io(*, write):
    """Check on the originating task before dispatching disk I/O to the pool."""
    from gsuid_core.pool import to_thread

    def decorate(func):
        submit = to_thread(func)

        @wraps(func)
        def dispatch(path, *args):
            region = folder(write=write)
            path = checked_file(region, path)
            for value in args:
                if isinstance(value, Path):
                    checked_file(region, value)
                elif isinstance(value, bytes):
                    check_size(value)
                else:
                    raise Unsupported("invalid image operation")
            return submit(path, *args)

        return dispatch

    return decorate


def checked_file(region, path):
    path = region.checked(path)
    if path.parent == region.path or path.is_dir():
        raise Unsupported("expected an image in a private library folder")
    return path


def check_size(data):
    from sayu_compat import MAX_INPUT_IMAGE_BYTES

    if not isinstance(data, bytes) or len(data) > MAX_INPUT_IMAGE_BYTES:
        raise Unsupported("invalid or oversized image")


def preflight(prepared, source_user):
    from gsuid_core.ai_core.meme.normalize import PreparedMeme

    checked_fields({"source_user": source_user})
    if not isinstance(prepared, PreparedMeme):
        raise Unsupported("expected a normalized image")
    check_size(prepared.data)


def purge_paths(rows):
    region = folder(write=True)
    for _, name in rows:
        checked_file(region, join(region.path, name))


def counts():
    from plugin_ai.conversation import current

    grant = owner()
    key = (__name__, grant.actor, grant.adapter)
    services = current().services
    if key not in services:
        services[key] = SimpleNamespace(_daily_counts={}, _rejected_ids=set())
    return services[key]


def check_message(ev, *, write=False):
    from plugin_ai.outbound import check_event
    from target_transport import current_reply

    check_event(ev)
    grant = owner(write=write)
    if write:
        _check_write()
    route = current_reply()
    if ev.group_id and (route is None or ev.group_id != route.group):
        raise Unsupported("a group image library requires the current conversation")
    if not ev.group_id and write and route and route.receiver and route.receiver != grant.adapter:
        # The upstream term tool uses bot_id as its self scope. Do not
        # persist a term if its corresponding node is outside our grant.
        raise Unsupported("the bot identity cannot own this term")
