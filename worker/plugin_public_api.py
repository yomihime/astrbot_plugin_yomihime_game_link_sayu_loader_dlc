"""Bounded transport for the pinned GsCore public game-data providers."""

import asyncio
from hashlib import sha256
import json
from pathlib import Path
from importlib import import_module
import sys
from urllib.parse import urlsplit


API_VERSION = "0.13.0"
HEADER = {"User-Agent": f"gsuid-utils/{API_VERSION}"}
MAX_BODY = 8 * 1024 * 1024


async def public_get(url, *, params=None):
    from httpx2 import AsyncClient, Response
    from resource_broker import CLIENT, ambr_asset
    from port_errors import Unsupported

    from linked_media_reader import read_parent
    published = await read_parent(url, params)
    if published is not None:
        return Response(200, headers={"Content-Type": "application/json"}, content=published)
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc not in {
        "akashadata.feixiaoqiu.com",
        "gi.yatta.moe",
        "enka.network",
        "genshin.honeyhunterworld.com",
    }:
        raise ValueError("unsupported public API origin")
    if CLIENT is not None:
        if params or not ambr_asset(url):
            raise Unsupported("public query is outside the static resource profile")
        status, headers, body = await asyncio.to_thread(CLIENT.read, url, MAX_BODY)
        return Response(status, headers=headers, content=body)
    async with AsyncClient(
        follow_redirects=False, timeout=30, trust_env=False
    ) as client:
        async with client.stream("GET", url, headers=HEADER, params=params) as response:
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                if len(body) + len(chunk) > MAX_BODY:
                    raise ValueError("public API response exceeds size limit")
                body.extend(chunk)
            # Streamed content is already decoded by HTTPX.
            return Response(
                response.status_code,
                headers={"Content-Type": response.headers.get("content-type", "")},
                content=bytes(body),
            )


def install_public_api():
    # Keep IP counters and mutable curve tables within a single plugin generation.
    core = sys.modules["gsuid_core"]
    local = str(Path(__file__).parent / "plugin_local_ports")
    if local not in core.__path__:
        core.__path__.append(local)
    sys.modules.pop("gsuid_core.security_manager", None)
    sys.modules.pop("gsuid_core.utils.playwright_autofix", None)
    ambr = sys.modules.get("gsuid_core.utils.api.ambr")
    if ambr is not None:
        vars(ambr).pop("utils", None)
    sys.modules.pop("gsuid_core.utils.api.ambr.utils", None)
    # Pure type declarations and constants from Genshin-bots/gsuid_core at
    # 96cd7353be3100ff982bccc33e554961837c778e (licenses/gsuid_core-COPYING.txt).
    api = sys.modules["gsuid_core.utils.api"]
    directory = str(Path(__file__).parent / "plugin_public_ports")
    if directory not in api.__path__:
        api.__path__.append(directory)
    sys.modules.pop(api.__name__ + ".utils", None)
    import_module(api.__name__ + ".utils")
    minigg = sys.modules.get("gsuid_core.utils.api.minigg")
    if minigg is not None:
        minigg.__path__.append(str(Path(directory) / "minigg"))
        models = import_module(minigg.__name__ + ".models")
        for name in (
            "Food",
            "Costs",
            "Enemy",
            "Domain",
            "Weapon",
            "Artifact",
            "Material",
            "Character",
            "WeaponStats",
            "CharacterStats",
            "CharacterTalents",
            "CharacterConstellations",
        ):
            setattr(minigg, name, getattr(models, name))
        minigg.__all__ = ["request", "exception", "models"]


def install_provider_facades():
    """Publish lazy package exports after binding private transports and schema modules."""
    for package in ("minigg", "mys"):
        name = "gsuid_core.utils.api." + package
        bound = sys.modules.pop(name)
        facade = import_module(name)
        # Keep the exact transport implementations in sys.modules. Only public
        # symbol resolution goes through the registered meta provider.
        for path in bound.__path__:
            if path not in facade.__path__:
                facade.__path__.append(path)
        if package == "mys":
            for leaf in ("base_request", "account_request", "bbs_request", "sign_request", "tools"):
                setattr(facade, leaf, getattr(bound, leaf))


def cache_data(func):
    from plugin_data_store import storage_lifetime

    check_generation = storage_lifetime()

    async def wrapper(*args, **kwargs):
        check_generation()
        from gsuid_core.data_store import get_res_path
        from plugin_minigg import MiniGG, cached_json

        identifier = (
            kwargs.get("id", kwargs.get("name", args[0] if args else func.__name__))
            or func.__name__
        )
        root = Path(get_res_path()).resolve()
        path = MiniGG(root).cache_file(
            kwargs.get("cache_path"), func.__name__, identifier
        )
        from plugin_bindings import _current
        from port_errors import Unsupported

        owner = _current.get()
        # A read-only dependency can query private plugin rows without any
        # account grants. Its results must never enter the public resource tree,
        # even after an inherited owner context has expired.
        if owner is None or not (owner.private or owner.account_records or owner.writable
                                 or owner.uid_read or owner.uid_write or owner.preferences):
            async def public_result():
                check_generation()
                value = await func(*args, **kwargs)
                check_generation()
                return value

            value = await cached_json(path, public_result)
            check_generation()
            return value

        # Custom decorators may cache private session results with an identical
        # function name and key for every caller. Never publish them as resources.
        import plugin_orm
        from plugin_record_tasks import record_owner

        runtime = plugin_orm._runtime
        task = asyncio.current_task()
        grant = owner if owner.task is task else record_owner(runtime, owner, task)

        def check():
            check_generation()
            if (runtime is None or not runtime.live() or grant is None or not grant.active
                    or grant.task is not asyncio.current_task() or task.cancelling()):
                raise Unsupported("private cache requires the current owner task")

        check()
        rights = (
            owner.writable, owner.account_records, owner.uid_read, owner.uid_write,
            owner.preferences, owner.plugin_data, owner.mcp_credentials,
            owner.subscription_target is not None,
        )
        identity = json.dumps([owner.adapter, owner.actor, rights, path.relative_to(root).as_posix()]).encode()
        target = root.parent / "owner_cache" / (sha256(identity).hexdigest() + ".json")
        if target.resolve() != target or (target.exists() and (
                not target.is_file() or target.stat().st_nlink != 1)):
            raise Unsupported("invalid private cache entry")

        async def compute():
            check()
            value = await func(*args, **kwargs)
            check()
            return value

        value = await cached_json(target, compute)
        check()
        return value

    return wrapper
