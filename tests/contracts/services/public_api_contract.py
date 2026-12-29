"""Compare native and worker public API calls, caching and transport errors.

Use the reference interpreter. Both comparisons accept a packaged worker.
"""

import asyncio
import hashlib
import importlib
import json
import logging
import sys
import tempfile
import warnings
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from contracts.support.native_contract import ROOT, offline
from contracts.support.reference import COMMIT, REFERENCE, copy_reference


async def exercise(cache_name):
    import httpx2
    from gsuid_core.data_store import get_res_path
    from PIL import Image

    requests = []
    payload = None
    status = 200

    def transport(request):
        requests.append(
            {
                "method": request.method,
                "url": str(request.url),
                "user_agent": request.headers.get("user-agent"),
            }
        )
        return httpx2.Response(
            status,
            content=payload.encode("utf8") if isinstance(payload, str) else payload,
        )

    client = httpx2.AsyncClient
    with patch.object(
        httpx2,
        "AsyncClient",
        lambda **kw: client(transport=httpx2.MockTransport(transport), **kw),
    ):
        from gsuid_core.utils.api.akashadata import request as akasha
        from gsuid_core.utils.api.ambr import request as ambr
        from gsuid_core.utils.api.enka import request as enka
        from gsuid_core.utils.api.hhw import request as hhw
        from gsuid_core.utils.api.utils import cache_data

        cache = get_res_path(cache_name)
        daily = '{"code":200,"data":{"monday":{"alpha":{"id":11},"beta":{"id":12}}}}'
        items = '{"code":200,"data":{"items":{"A":{"name":"example"}}}}'
        details = '{"code":200,"data":{"records":[1,2]}}'
        html = (
            '<section id="Variant #1">'
            + "".join(f"<td>Monsters</td><td><a>enemy-{i}</a></td>" for i in range(6))
            + "</section>"
        )

        results = []
        calls = []

        async def sample(name, *, cache_path):
            calls.append(name)
            return {"title": name}

        cached = cache_data(func=sample)
        assert cached.__name__ == "wrapper"
        for _ in range(2):
            assert await cached(name="chapter", cache_path=cache) == {"title": "chapter"}
        assert calls == ["chapter"]
        results.append({"case": "cache_decorator", "calls": calls})
        for label, function, text in (
            (
                "abyss",
                akasha.get_akasha_abyss_info,
                'var static_abyss_total ={"team_list":[{"ac":2}]}',
            ),
            (
                "character",
                akasha.get_akasha_all_char_info,
                'var static_card_details ={"1":{"weapons":"[1,2]"}}',
            ),
            (
                "rank",
                akasha.get_akasha_abyss_rank,
                'var static_schedule_version_dict ={"a":1};var static_abyss_record_dict ={"usage_list":[1]}',
            ),
            (
                "schedule",
                lambda: akasha.get_akasha_abyss_rank(True),
                'var static_schedule_version_dict ={"a":1};var static_abyss_record_dict ={"usage_list":[1]}',
            ),
            ("bad_rank", akasha.get_akasha_abyss_rank, "{}"),
            ("malformed", akasha.get_akasha_abyss_info, "{"),
            ("ambr_daily", ambr.get_ambr_daily_data, daily),
            ("ambr_event", ambr.get_ambr_event_info, '{"event":1}'),
            ("char_list", ambr.get_ambr_char_list, items),
            ("weapon_list", ambr.get_ambr_weapon_list, items),
            ("relic_list", ambr.get_ambr_reliquary_list, items),
            (
                "char_data",
                lambda: ambr.get_ambr_char_data(9, cache_path=cache),
                details,
            ),
            (
                "char_cache_hit",
                lambda: ambr.get_ambr_char_data(9, cache_path=cache),
                "{}",
            ),
            (
                "weapon_data",
                lambda: ambr.get_ambr_weapon_data(9, cache_path=cache),
                details,
            ),
            (
                "relic_data",
                lambda: ambr.get_ambr_reliquary_data(9, cache_path=cache),
                details,
            ),
            (
                "monster_data",
                lambda: ambr.get_ambr_monster_data(9, cache_path=cache),
                details,
            ),
            (
                "gcg_detail",
                lambda: ambr.get_ambr_gcg_detail(9, cache_path=cache),
                details,
            ),
            ("gcg_list", ambr.get_ambr_gcg_list, details),
            ("monster_list", ambr.get_ambr_monster_list, details),
            ("upgrade", ambr.get_all_upgrade, details),
            ("book_list", ambr.get_all_book_id, items),
            ("book", lambda: ambr.get_book_volume(1), details),
            ("story", lambda: ambr.get_story_data(1), '{"code":200,"data":"story"}'),
            ("ambr_error", ambr.get_all_upgrade, '{"code":404}'),
            ("ambr_bad_schema", ambr.get_all_upgrade, "{}"),
            ("enka", lambda: enka.get_enka_info("100000001"), '{"ttl":20}'),
            ("hhw_raw", hhw.get_abyss_review_raw, html),
            ("hhw_parse", lambda: hhw.get_abyss_review(html.encode(), 1, 12), ""),
            ("hhw_missing", lambda: hhw.get_abyss_review(html.encode(), 99, 12), ""),
        ):
            payload = text
            try:
                value = await function()
                result = {"value": value.decode() if isinstance(value, bytes) else value}
            except Exception as exc:
                result = {"error": type(exc).__name__, "message": str(exc)}
            results.append({"case": label, **result})
        icon_buffer = BytesIO()
        Image.new("RGBA", (3, 7), (9, 1, 33, 255)).save(icon_buffer, "PNG")
        for case, status, filename, ui in (
            ("icon", 200, "sample", "ItemIcon"),
            ("icon_cached", 404, "sample", "ItemIcon"),
            ("icon_absent", 404, "other", None),
        ):
            payload = icon_buffer.getvalue()
            icon = await ambr.get_ambr_icon("UI", filename, cache, ui_name=ui)
            results.append(
                {
                    "case": case,
                    "value": [icon.mode, list(icon.size), list(icon.getpixel((0, 0)))],
                }
            )
            icon.close()
        return {"requests": requests, "cases": results}


async def compare(work, worker):
    sys.addaudithook(offline)
    original = await exercise("native-fixture")
    providers = ("akashadata", "ambr", "enka", "hhw")
    for name in list(sys.modules):
        if any(name.startswith("gsuid_core.utils.api." + provider) for provider in providers):
            del sys.modules[name]
    sys.path.insert(0, str(worker))
    from plugin_public_api import install_public_api

    api = importlib.import_module("gsuid_core.utils.api")
    api.__path__ = []
    for provider in providers:
        if hasattr(api, provider):
            delattr(api, provider)
    install_public_api()
    actual = await exercise("worker-fixture")
    for provider in providers:
        request = sys.modules[f"gsuid_core.utils.api.{provider}.request"]
        if not Path(request.__file__).is_relative_to(worker):
            raise AssertionError(f"{provider} did not use the worker implementation")
    if actual != original:
        raise ValueError((original, actual))
    return actual


def transport_for(requests):
    from httpx2 import ConnectError, MockTransport, Response

    def handle(request):
        requests.append({"url": str(request.url), "timeout": request.extensions["timeout"]})
        query = request.url.params.get("query")
        if query == "offline":
            raise ConnectError("unavailable", request=request)
        if query == "ambiguous":
            return Response(200, json=["one", "two"])
        if query == "invalid":
            return Response(200, content=b"<html>")
        if query == "retcode":
            return Response(404, json={"retcode": -7})
        if query in ("404", "502", "429"):
            return Response(int(query), json={"error": "example"})
        if request.url.host == "map.minigg.cn":
            if request.url.params.get("map_id") == "missing":
                return Response(404, json={"map": "missing"})
            return Response(200, content=b"fixture-image", headers={"Content-Type": "image/jpeg"})
        if request.url.host == "genshin.minigg.cn":
            return Response(200, text="fixture audio")
        return Response(200, json={"title": "fixture", "name": query, "costs": {"a": 3}})

    return MockTransport(handle)


async def minigg_requests(api, cache, requests):
    responses = []

    async def call(name, *args, **kwargs):
        start = len(requests)
        try:
            value = await getattr(api, name)(*args, **kwargs)
            response = {"result": value.hex() if isinstance(value, bytes) else value}
        except Exception as exc:
            response = {"exception": type(exc).__name__, "message": str(exc)}
        responses.append({"call": name, **response, "requests": requests[start:]})

    jp = api.APILanguages.JP
    await call(
        "minigg_request",
        "/characters",
        "test",
        jp,
        match_categories=True,
        extra="custom",
    )
    await call("get_character_info", "fixture", cache_path=cache)
    await call("get_character_info", "fixture", result_languages=jp, cache_path=cache)
    await call("get_character_costs", "fixture", cache_path=cache)
    await call("get_character_costs", "ambiguous", cache_path=cache)
    await call("get_character_stats", "fixture", 90)
    await call("get_character_stats", "ambiguous", 1)
    await call("get_character_stats", "fixture", 0)
    await call("get_weapon_info", "ambiguous", cache_path=cache)
    await call("get_weapon_costs", "fixture", jp)
    await call("get_weapon_stats", "fixture", 90)
    await call("get_weapon_stats", "fixture", 91)
    for rank in (None, 0, 1, 6, 7):
        await call("get_constellation_info", "fixture", rank)
    await call("get_talent_info", "ambiguous", cache_path=cache)
    for kind in ("foods", "materials", "domains", "artifacts", "enemies", "other"):
        await call("get_others_info", kind, "fixture")
    for query in ("404", "502", "429", "invalid", "retcode", "offline"):
        await call("get_others_info", "foods", query)
    await call("get_map_data", "ore", "1", True)
    await call("get_map_data", "ore", "missing")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        await call("get_audio_info", "fixture", "line")
    return {
        "calls": responses,
        "deprecated": any(w.category is DeprecationWarning for w in caught),
        "cache": {
            file.relative_to(cache).as_posix(): json.loads(file.read_text("utf8"))
            for file in sorted(cache.rglob("*.json"))
        },
    }


async def compare_minigg(work, worker):
    sys.addaudithook(offline)
    from gsuid_core.utils.api.minigg import request as native
    from httpx2 import AsyncClient

    native_requests = []
    native_transport = transport_for(native_requests)
    with patch.object(
        native,
        "AsyncClient",
        lambda **kw: AsyncClient(transport=native_transport, **kw),
    ):
        reference = await minigg_requests(native, work / "native-cache", native_requests)
    sys.path.insert(0, str(worker))
    from types import ModuleType

    import plugin_minigg

    modules = {}

    def package(name):
        modules[name] = ModuleType(name)
        return modules[name]

    plugin_minigg.install_minigg(package, work / "worker-data")
    request = modules["gsuid_core.utils.api.minigg.request"]
    urls = {
        name: getattr(request, name) for name in ("MINIGG_AUDIO_URL", "MINIGG_URL", "MINIGG_MAP_URL")
    }
    assert urls == {name: getattr(native, name) for name in urls}
    worker_requests = []
    registered = request.minigg_request.__self__
    if getattr(registered, "catalog", False):
        # This oracle exercises the transport-level native data model. The
        # separate catalog contract exercises the registered public SDK route.
        from types import SimpleNamespace

        isolated = plugin_minigg.MiniGG(registered.root, transport=transport_for(worker_requests))
        tested = SimpleNamespace(
            **{name: getattr(isolated, name) for name in plugin_minigg.FUNCTIONS},
            minigg_request=isolated.minigg_request,
            APILanguages=request.APILanguages,
        )
    else:
        registered.transport = transport_for(worker_requests)
        tested = request
    result = await minigg_requests(tested, work / "worker-data/resources/test", worker_requests)
    if reference != result:
        for index, (original, actual) in enumerate(zip(reference["calls"], result["calls"])):
            if original != actual:
                raise AssertionError((index, original, actual))
        raise AssertionError("warning or cache differs")
    for name in plugin_minigg.FUNCTIONS:
        assert getattr(modules["gsuid_core.utils.api.minigg"], name) == getattr(request, name)
    return {**result, "urls": urls}


def compare_providers(parser, observe, *, minigg=False):
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.paths("output", required=False)
    parser.add_argument("--worker", type=Path, default=ROOT / "worker" if minigg else None)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="public-providers-") as tmp:
        work = Path(tmp)
        verified = copy_reference(args.reference, work)
        if args.worker is None:
            # Use only the already verified checkout, even with a custom --reference.
            from build_local import archive
            from sayu_build.bundle import worker_sources
            from sayu_build.hakush import verified_public_apis

            args.worker = work / "providers.pyz"
            args.worker.write_bytes(archive(worker_sources() | verified_public_apis(work)))
        sys.path.insert(0, str(work))
        try:
            result = asyncio.run(observe(work, args.worker.resolve()))
        finally:
            logging.shutdown()
            sys.excepthook = sys.__excepthook__
    if minigg:
        receipt = {
            "reference_commit": COMMIT,
            **verified,
            "worker_sha256": hashlib.sha256(args.worker.read_bytes()).hexdigest()
            if args.worker.is_file()
            else None,
            **result,
        }
        print(f"Matched {len(result['calls'])} calls and {len(result['cache'])} cache entries.")
    else:
        receipt = {"reference": COMMIT, **result}
        print(f"Matched {len(result['cases'])} public API cases.")
    if args.output:
        args.output.write_text(json.dumps(receipt, indent=2, ensure_ascii=not minigg), "utf8")


def run_case(parser):
    sys.stdout.reconfigure(encoding="utf8")
    sys.stderr.reconfigure(encoding="utf8")
    compare_providers(parser, compare)


def run_minigg(parser):
    compare_providers(parser, compare_minigg, minigg=True)
