"""Compare pinned web providers with in-memory HTTP and MCP transports."""

from contextlib import ExitStack, contextmanager, nullcontext
from functools import partial
from importlib import import_module
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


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


def probes(script="tests/contracts/ai/ai_search_contract.py"):
    return (
        ("ai_core.web_http", script, "fetch_json_get fetch_json_post"),
        *((f"ai_core.web_search.{name.lower()}_search", script, name.lower() + "_search " + extra)
          for name, extra in PROVIDERS.items()),
    )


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


async def check(loader):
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


async def exercise(side, worker):
    sys.addaudithook(offline)
    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
        return await check(False)
    sys.path.insert(0, str(worker))
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from sayu_compat import install
    from service_settings import management_scope

    data = Path.cwd() / "data"
    install("fixture", "", data)
    runtime = PluginRuntime(data)
    runtime.install(Path.cwd(), "fixture")
    try:
        with management_scope(writable=True):
            result = await check(True)
        from gsuid_core.ai_core.web_search import parallel_search as parallel

        async def retire_during_request(*args, **kwargs):
            await runtime.stop()
            return SimpleNamespace(structuredContent=RESULTS)

        with patch.object(parallel, "_call_parallel_mcp", retire_during_request):
            await failure(parallel.parallel_search(QUERY), Unsupported)
    finally:
        await runtime.stop()
    await failure(parallel.parallel_search(""), Unsupported)
    return result


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
