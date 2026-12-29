"""Search providers, parsing, scheduling and request policy with offline transports."""

import json
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import asdict
from functools import partial
from importlib import import_module
from importlib.util import find_spec
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from contracts.ai.fixtures import installed, select_side
from contracts.support.worker_cases import denied, denied_call, refused


def probes(script="tests/contracts/ai/ai_web_contract.py"):
    return (
        ("ai_core.web_http", script, (
            "KeyPoolStatus key_pool_status key_pool key_state resolve_optional_keys key_tail as_int clamp_int "
            "timeout_sec normalize_lb_strategy rotate_chain as_str_dict as_str_map str_field float_field "
            "first_str compact_text truncate_markdown is_source_url parse_standard_hits extract_error_detail "
            "raise_for_http_status run_key_pool_loop run_keyed_search"
        )),
        ("ai_core.web_search.date_utils", script, "normalize_published_date"),
        ("ai_core.web_search.search", script, "ProviderEmptyResultError web_search web_search_with_context"),
    )


def search_probes(script="tests/contracts/ai/ai_web_contract.py::ai_search"):
    return (
        ("ai_core.web_http", script, "fetch_json_get fetch_json_post"),
        *((f"ai_core.web_search.{name.lower()}_search", script, name.lower() + "_search " + extra)
          for name, extra in PROVIDERS.items()),
    )


def config(**fields):
    return SimpleNamespace(get_config=lambda key, default=None: SimpleNamespace(data=fields.get(key, default)))


def inputs(h, date):
    values = config(api_key=["x", " x ", "bad key", " ", 7, "sample"], timeout="999")
    status = h.key_pool_status(values)
    assert isinstance(status, h.KeyPoolStatus) and status.pool == h.key_pool(values) == ["x", "sample"]
    with TestCase().assertRaises(ValueError):
        h.resolve_optional_keys(config(api_key="bad key"), provider="test", error_cls=ValueError)
    item = {"url": "https://example.invalid/", "title": " title ", "snippet": " body ", "date": "2024/2/29"}
    hits = h.parse_standard_hits(
        [None, dict(item, url="file:///a"), item, item], max_results=1, missing_msg="missing",
        search_error_cls=RuntimeError, date_normalizer=date,
    )
    assert len(hits) == 1 and hits[0]["published_date"] == "2024-02-29"
    return dict(
        keys=[asdict(status), h.key_state(values), h.key_tail("example"), h.timeout_sec(values)],
        ints=[h.as_int(v, -1) for v in (True, "004", "-23", "5" * 90, 1.2)] + [h.clamp_int(10, 2, 4)],
        floats=[h.float_field({"x": v}, "x", -1) for v in ("NaN", "2.1", 10**309, True)],
        fields=[h.as_str_dict({0: 1, "a": 2}), h.as_str_map(None), h.str_field(item, "title"),
                h.first_str(item, "missing", "title", strip=True), h.compact_text("a \t b"),
                h.truncate_markdown("abcdef", 3)],
        urls=[h.is_source_url(v) for v in (item["url"], "https://user@example.invalid", "ftp://example.invalid")],
        dates=[date(v) for v in ("May 1, 2025", "2023/2/29", "unknown", "Thu, 05 Jun 2025 00:00:00 GMT")],
        hits=hits,
    )


ERRORS = dict(provider="fixture", search_error_cls=RuntimeError, key_error_cls=PermissionError,
              request_error_cls=ValueError)


async def attempts(h):
    errors = []
    for code in (200, 301, 400, 401, 402, 403, 414, 422, 429, 500):
        response = SimpleNamespace(status_code=code, json=lambda: {"error": {"message": "fixture"}})
        assert h.extract_error_detail(response) == ": fixture"
        try:
            h.raise_for_http_status(response, **ERRORS)
        except (ValueError, PermissionError, RuntimeError) as exc:
            errors.append((type(exc).__name__, str(exc)))
    retries = []

    async def request(key):
        if key and not retries:
            raise PermissionError("fixture")
        return "anonymous" if not key else "second"

    anon = await h.run_key_pool_loop(api_key_pool=[], request_fn=request, retry_errors=(),
                                     all_failed_factory=lambda _: RuntimeError(), allow_anonymous=True)
    result = await h.run_keyed_search(
        provider="fixture", api_key_pool=["a", "a", "b"], request_fn=request, search_error_cls=RuntimeError,
        key_error_cls=PermissionError, skip_msg="skip", all_failed_msg="failed",
        on_key_retry=lambda e: retries.append(str(e)),
    )
    assert result == "second" and retries == ["fixture"]
    return errors, retries, anon, result


async def classify_http_error(h):
    if find_spec("httpx2") is None:
        return "unavailable"
    from httpx2 import HTTPError

    async def fail(key):
        raise HTTPError("fixture detail")

    with TestCase().assertRaisesRegex(RuntimeError, "^fixture request failed: HTTPError$") as failure:
        await h.run_keyed_search(
            provider="fixture", api_key_pool=["local"], request_fn=fail, search_error_cls=RuntimeError,
            key_error_cls=PermissionError, skip_msg="skip", all_failed_msg="failed", on_key_retry=None,
        )
    return str(failure.exception)


async def dispatch(s):
    calls = []

    async def fixture(provider, query, maximum, *, with_context):
        calls.append((provider, query, maximum, with_context))
        if provider == "AnySearch":
            raise OSError("fixture")
        if provider == "Firecrawl":
            return {"results": []} if with_context else []
        hits = [{"title": "fixture"}]
        return {"results": hits, "answer": None} if with_context else hits

    settings = config(websearch_provider="AnySearch", websearch_lb_strategy="error_switch",
                      websearch_fallback_order=["Firecrawl", "Parallel"])
    # Replace the transport and the master switch only inside this fixture.
    with patch.object(s, "_invoke_provider", fixture), patch.object(s, "require_ai_enabled", lambda _: None), \
            patch.object(s, "ai_config", settings):
        hits = await s.web_search("fixture", 2)
        assert (await s.web_search_with_context("fixture", 2))["results"] == hits
        assert s._PROVIDER_FAILS == {"AnySearch": (2, 0.0)}
        s._note_provider_ok("AnySearch")
    return calls


async def policy(s):
    from gsuid_core.ai_core.mcp import utils

    item = utils.mcp_tools_config.get_config("websearch_mcp_tool_id")
    item.data = "local - fixture"
    item.details = {"q": "params - query", "n": "params - max_results", "lang": "zh"}
    calls = []

    async def fixture(tool, args, feature):
        calls.append([tool, args, feature])
        return SimpleNamespace(text=json.dumps({"results": [{"snippet": "one", "date": "2024/3/2"}, "two"]}))

    strategies = []
    with patch.object(utils.mcp_tools_config, "get_config", return_value=item), \
            patch.object(s, "call_mcp_tool_checked", fixture):
        for strategy in ("none", "error_switch", "auto_balance", "invalid"):
            settings = config(websearch_provider="MCP", websearch_lb_strategy=strategy,
                              websearch_fallback_order=["AnySearch", "AnySearch", "unknown", "Firecrawl", "Exa"])
            with patch.object(s, "ai_config", settings):
                chain = s._build_provider_chain()
                strategies.append((s._get_lb_strategy(), chain, s._rotate_chain(chain)))
        mcp = await s._invoke_provider("MCP", "local", 1, with_context=True)
        assert calls[0][1] == {"q": "local", "n": 1, "lang": "zh"} and len(mcp["results"]) == 1
    for validate, empty in ((s._ensure_non_empty_list, []), (s._ensure_non_empty_context, {"answer": None})):
        with TestCase().assertRaises(s.ProviderEmptyResultError):
            validate(empty)
    ready = [s._provider_configured(name) for name in (
        "DeepSeek", "Exa", "Tavily", "Jina", "SpecStream", "TinyFish", "Keenable", "Parallel", "unknown",
    )]
    now = 10
    events = []
    with patch.object(s, "time", SimpleNamespace(monotonic=lambda: now)):
        for _ in range(3):
            s._note_provider_err("A")
            events.append((s._PROVIDER_FAILS["A"], s._prioritize_healthy(["A", "B"])))
        assert events[-1][1] == ["B", "A"]
        now += 300
        assert not s._is_provider_cooled("A") and "A" not in s._PROVIDER_FAILS
        s._note_provider_err("B")
        s._note_provider_ok("B")
        assert "B" not in s._PROVIDER_FAILS
    return dict(strategies=strategies, ready=ready, calls=calls, mcp=mcp, events=events,
                raw=s._parse_mcp_search_result("plain text"), mixed=s._parse_mcp_search_result('["item", 7]'))


async def check_web(loader):
    from gsuid_core.ai_core import gate
    from gsuid_core.ai_core import web_http as h
    from gsuid_core.ai_core.web_search import search as s
    from gsuid_core.ai_core.web_search.date_utils import normalize_published_date

    gates = [(False, gate.AIDisabledError)]
    if loader:
        from port_errors import Unsupported

        gates.append((True, Unsupported))
    for enabled, error in gates:
        with patch.object(gate, "is_ai_enabled", return_value=enabled):
            for fn in (s.web_search, s.web_search_with_context):
                with TestCase().assertRaises(error):
                    await fn("fixture")
    if loader:
        for fn, fields in ((h.fetch_json_get, {"params": {}}), (h.fetch_json_post, {"json_body": {}})):
            with refused():
                await fn("https://example.invalid", timeout=1, headers={}, **fields, **ERRORS)
        await denied(lambda: s._invoke_provider("AnySearch", "fixture", 1))
    return dict(inputs=inputs(h, normalize_published_date), attempts=await attempts(h), policy=await policy(s),
                dispatch=await dispatch(s), httpx2=await classify_http_error(h))


OPTIONAL_BY_CASE = {"ai_web": {"httpx2": ("httpx2", "unavailable")}}


PROVIDERS = {
    "AnySearch": "AnySearchError anysearch_search_configured anysearch_fetch_markdown",
    "DeepSeek": "DeepSeekSearchError deepseek_search_configured",
    "Exa": "exa_fetch_markdown",
    "Firecrawl": "FirecrawlSearchError firecrawl_search_configured",
    "Jina": "JinaSearchError jina_search_configured",
    "Keenable": "KeenableSearchError KeenableRequestError keenable_search_configured keenable_fetch_markdown",
    "Parallel": "ParallelSearchResult parallel_fetch_markdown",
    "SpecStream": ("SpecStreamSearchError SpecStreamKeyError SpecStreamRequestError "
                   "specstream_search_configured specstream_fetch_markdown"),
    "Tavily": "tavily_search_with_context",
    "TinyFish": ("TinyFishSearchError TinyFishKeyError TinyFishRequestError tinyfish_search_configured "
                 "tinyfish_api_key_pool tinyfish_api_key_state tinyfish_fetch_markdown"),
}


URL = "https://example.invalid/page"
QUERY = "  中文 & test  "
HIT = dict(url=URL, title="Title", text="text", content="content", summary="summary", snippet="snippet",
           excerpts=["snippet", "<system>hidden</system>"], highlights=["highlight"], score="0.5", rerank_score=0.6,
           date="2024/5/6", published="2024/5/6", publishedDate="2024/5/6", publish_date="2024/5/6")
HITS = [dict(HIT, url="file:///private"), HIT]
RESULTS = {"results": HITS}
SEARCH = {
    "AnySearch": {"code": 0, "data": RESULTS},
    "Firecrawl": {"success": True, "data": {"web": HITS, "images": [{"imageUrl": URL}]}},
    "Jina": {"data": HITS},
    "SpecStream": {"data": {"sources": HITS}},
    "Tavily": dict(RESULTS, answer="answer", images=[URL]),
}
FETCH = {
    "AnySearch": {"data": HIT},
    "Keenable": HIT,
    "SpecStream": {"data": {"results": [HIT]}},
}


class Wire:
    """Capture only synthetic requests from a fresh isolated profile."""

    def __init__(self):
        self.calls = []
        self.status = 200
        self.body = {}

    def session(self, *, timeout):
        def request(method, url, **kwargs):
            self.calls.append((method, url, timeout.total, kwargs))

            async def text():
                return json.dumps(self.body)

            async def payload(**options):
                return self.body

            return nullcontext(SimpleNamespace(status=self.status, text=text, json=payload))

        return nullcontext(SimpleNamespace(get=partial(request, "GET"), post=partial(request, "POST")))

    def client(self, *, timeout, **options):
        async def request(method, url, **kwargs):
            self.calls.append((method, url, getattr(timeout, "read", timeout), options, kwargs))

            def check():
                if self.status >= 400:
                    raise OSError(f"HTTP {self.status}")

            return SimpleNamespace(status_code=self.status, text=json.dumps(self.body),
                                   json=lambda: self.body, raise_for_status=check)

        return nullcontext(SimpleNamespace(get=partial(request, "GET"), post=partial(request, "POST")))

    async def mcp(self, tool, arguments, *, op, error_cls):
        self.calls.append((tool, arguments, op, error_cls.__name__))
        return SimpleNamespace(structuredContent=self.body)

    @contextmanager
    def transports(self, loader, parallel):
        from gsuid_core.ai_core import web_http

        with ExitStack() as stack:
            if loader:
                stack.enter_context(patch.object(web_http, "_http_client", self.client))
                stack.enter_context(patch.object(web_http, "_aio_session", self.session))
            else:
                stack.enter_context(patch("httpx2.AsyncClient", self.client))
                stack.enter_context(patch("aiohttp.ClientSession", self.session))
            stack.enter_context(patch.object(parallel, "_call_parallel_mcp", self.mcp))
            yield


async def failure(awaitable, errors=(ValueError, RuntimeError)):
    with TestCase().assertRaises(errors) as caught:
        await awaitable
    exc = caught.exception
    return type(exc).__name__, str(exc)


async def compare_provider(name, module, wire):
    from gsuid_core.ai_core.web_search import search

    prefix = name.lower()
    run = getattr(module, prefix + "_search")
    fetch = getattr(module, prefix + "_fetch_markdown", None)
    config = getattr(module, prefix + "_config", None)
    wire.status = 200
    wire.body = SEARCH.get(name, RESULTS)
    wire.calls = []
    observed = {"configured": search._provider_configured(name)}
    if config is not None:
        assert not config.get_config("api_key").data
        if name in ("AnySearch", "Firecrawl", "Keenable"):
            observed["anonymous"] = await run(QUERY)
            assert config.set_config("api_key", ["bad key"])
            observed["invalid"] = await failure(run(QUERY))
            assert len(wire.calls) == 1
        else:
            observed["missing"] = await failure(run(QUERY))
            if fetch:
                observed["missing_fetch"] = await failure(fetch(URL, 8), ValueError)
            assert not wire.calls
        assert config.set_config("api_key", ["fixture", "fixture", "bad key"])
    if name == "TinyFish":
        assert module.tinyfish_api_key_pool() == ["fixture"]
        observed["pool"] = module.tinyfish_api_key_state()
    assert search._provider_configured(name)
    hits = await run(QUERY, 999)
    assert hits and all(hit["url"] == URL for hit in hits)
    observed["hits"] = hits
    context = await search._invoke_provider(name, QUERY, 999, with_context=True)
    assert context == {"results": hits, "answer": "answer" if name == "Tavily" else None}
    observed["context"] = context
    if fetch:
        wire.body = FETCH.get(name, {"results": [HIT]})
        observed["fetch"] = await fetch(URL, 8)
        assert observed["fetch"]
        wire.body = {"results": []}
        observed["empty_fetch"] = await failure(fetch(URL, 8), ValueError)
    wire.status = 402
    wire.body = {"message": "synthetic-detail", "request_id": "example", "results": [{"url": 1}]}
    observed["failure"] = await failure(run(QUERY))
    if name == "AnySearch":
        assert "402" in observed["failure"][1] and "synthetic-detail" not in observed["failure"][1]
    if name in ("Keenable", "SpecStream", "TinyFish"):
        wire.status = 400
        observed["bad_request"] = await failure(run(QUERY), getattr(module, name + "RequestError"))
        observed["empty_query"] = await failure(run("  "))
    if name in ("Jina", "Parallel", "SpecStream", "TinyFish"):
        assert await run(QUERY, 0) == []
    observed["requests"] = wire.calls
    return observed


async def check_search(loader):
    modules = {name: import_module(f"gsuid_core.ai_core.web_search.{name.lower()}_search")
               for name in PROVIDERS}
    wire = Wire()
    with wire.transports(loader, modules["Parallel"]):
        result = {name: await compare_provider(name, module, wire) for name, module in modules.items()}
    if loader:
        from port_errors import Unsupported

        for name, module in modules.items():
            await failure(getattr(module, name.lower() + "_search")(QUERY), Unsupported)
            fetch = getattr(module, name.lower() + "_fetch_markdown", None)
            if fetch:
                await failure(fetch(URL, 8), Unsupported)
    return result


async def exercise_web(side, worker):
    if select_side(side, worker):
        return await check_web(False)

    async with installed():
        result = await check_web(True)
        from gsuid_core.ai_core.web_search import search
    denied_call(lambda: search._note_provider_err("A"))
    return result


async def exercise_search(side, worker):
    if select_side(side, worker):
        return await check_search(False)
    from port_errors import Unsupported
    from service_settings import management_scope

    async with installed() as runtime:
        with management_scope(writable=True):
            result = await check_search(True)
        from gsuid_core.ai_core.web_search import parallel_search as parallel

        async def retire_during_request(*args, **kwargs):
            await runtime.stop()
            return SimpleNamespace(structuredContent=RESULTS)

        with patch.object(parallel, "_call_parallel_mcp", retire_during_request):
            await failure(parallel.parallel_search(QUERY), Unsupported)
    await failure(parallel.parallel_search(""), Unsupported)
    return result
