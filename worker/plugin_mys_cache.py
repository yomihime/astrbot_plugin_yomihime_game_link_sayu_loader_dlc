"""Sync and async gs_cache decorators for profile-local Sayu packages."""

from base64 import b64decode, b64encode
from collections.abc import MutableMapping
from functools import wraps
import hashlib
import inspect
from io import BytesIO
import json
from pathlib import Path
from secrets import token_bytes
import time

import plugin_bindings
from port_errors import Unsupported


def _argument_key(args, kwargs, salt=b""):
    parts = []
    for arg in (*args, *kwargs.values()):
        if isinstance(arg, (str, int, float, tuple, Path)):
            parts.append(repr(arg))
        elif isinstance(arg, (dict, list)):
            parts.append(json.dumps(arg, sort_keys=isinstance(arg, dict)))
    return hashlib.sha256(salt + json.dumps(parts).encode()).digest()


def _lease_cache():
    from plugin_mys import _current_account, _owns_task

    owner = plugin_bindings._current.get()
    if not owner or not owner.active or not _owns_task(owner):
        return None
    grant = _current_account.get()
    if grant is not None:
        if not grant.active or not owner.writable or grant.owner is not owner or not _owns_task(grant):
            return None
        return grant.cache
    return vars(owner).setdefault("_plugin_cache", {})


class _CacheView(MutableMapping):
    """Check the current lease even when a plugin retains a bucket."""

    def __init__(self, entries):
        self._entries = entries

    def __len__(self):
        return len(self._entries() or {})

    def __iter__(self):
        return iter(self._entries() or {})

    def __getitem__(self, key):
        return (self._entries() or {})[key]

    def __setitem__(self, key, value):
        store = self._entries()
        if store is None:
            raise Unsupported("plugin cache writes require an active delivery")
        store[key] = value

    def __delitem__(self, key):
        del (self._entries() or {})[key]

    def copy(self):
        return dict(self)


class _PluginCache(_CacheView):
    def __getitem__(self, stamp):
        store = self._entries()
        bucket = (store or {})[stamp]

        def entries():
            if self._entries() is not store:
                raise Unsupported("cache bucket belongs to another delivery")
            return bucket

        return _CacheView(entries)


def _for_hit(value):
    from PIL import Image

    if isinstance(value, Image.Image):
        buffer = BytesIO()
        value.save(buffer, format="JPEG")
        value = buffer.getvalue()
    elif isinstance(value, str) and value.startswith("base64://"):
        value = b64decode(value[9:])
    if isinstance(value, bytes):
        return "base64://" + b64encode(value).decode("ascii")
    return value


def cache_decorator(expire_time=3600, *, check_generation=None, cache=None):
    def decorate(func):
        if check_generation:
            check_generation()
        # Public keys must not reveal arguments or collide across functions.
        salt = token_bytes(16) if cache is not None else b""

        def lookup(args, kwargs):
            started = time.time() if cache is not None else time.monotonic()
            if check_generation and cache is None:
                check_generation()
            store = cache._entries() if cache is not None else _lease_cache()
            expired = []

            def prune():
                for stamp in expired:
                    store.pop(stamp, None)

            if store is not None and cache is not None:
                key = func.__name__ + "_" + _argument_key(args, kwargs, salt).hex()
                for stamp, bucket in store.items():
                    if started - stamp > expire_time:
                        expired.append(stamp)
                    elif key in bucket:
                        prune()
                        return bucket[key], None
            elif store is not None:
                key = (func, _argument_key(args, kwargs))
                entry = store.get(key)
                if entry is not None and entry[0] >= started:
                    return entry[1], None
                store.pop(key, None)

            def save(value):
                if check_generation:
                    check_generation()
                if store is None:
                    return value
                if cache is not None and cache._entries() is not store:
                    raise Unsupported("plugin cache delivery has ended")
                # Native misses prune only after the callback returns normally.
                prune()
                if value is None:
                    return value
                hit = _for_hit(value)
                if cache is not None:
                    store.setdefault(started, {}).setdefault(key, hit)
                else:
                    store[key] = (started + expire_time, hit)
                return value

            return None, save

        if inspect.iscoroutinefunction(func):

            @wraps(func)
            async def async_call(*args, **kwargs):
                value, save = lookup(args, kwargs)
                if save is not None:
                    return save(await func(*args, **kwargs))
                if isinstance(value, Path):
                    from gsuid_core.utils.image.convert import convert_img

                    value = await convert_img(value)
                    if check_generation:
                        check_generation()
                return value

            return async_call

        @wraps(func)
        def sync_call(*args, **kwargs):
            value, save = lookup(args, kwargs)
            if save is not None:
                return save(func(*args, **kwargs))
            if isinstance(value, Path):
                from gsuid_core.utils.image.convert import convert_img_sync

                return convert_img_sync(value)
            return value

        return sync_call

    return decorate


def install_cache(package):
    from gsuid_core.data_store import get_res_path
    from plugin_data_store import storage_lifetime

    check = storage_lifetime()
    slot = object()

    def entries():
        check()
        store = _lease_cache()
        # Never expose the credential transport's own memoized records.
        return None if store is None else store.setdefault(slot, {})

    cache = _PluginCache(entries)

    def gs_cache(expire_time=3600):
        check()
        return cache_decorator(expire_time, check_generation=check, cache=cache)

    module = package("gsuid_core.utils.cache")
    module.gs_cache = gs_cache
    module.CACHE = cache
    module.IMAGE_CACHE = get_res_path("IMAGE_CACHE")
