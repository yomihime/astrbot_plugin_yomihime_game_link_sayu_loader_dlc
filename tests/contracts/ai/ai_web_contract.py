"""Compare pinned web parsing, request policy and search scheduling offline."""

from dataclasses import asdict
from importlib.util import find_spec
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
    with TestCase().assertRaises(s.ProviderEmptyResultError):
        s._ensure_non_empty_list([])
    with TestCase().assertRaises(s.ProviderEmptyResultError):
        s._ensure_non_empty_context({"answer": None})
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


async def check(loader):
    from gsuid_core.ai_core import gate, web_http as h
    from gsuid_core.ai_core.web_search import search as s
    from gsuid_core.ai_core.web_search.date_utils import normalize_published_date

    with patch.object(gate, "is_ai_enabled", return_value=False):
        for fn in (s.web_search, s.web_search_with_context):
            with TestCase().assertRaises(gate.AIDisabledError):
                await fn("fixture")
    if loader:
        from port_errors import Unsupported

        with patch.object(gate, "is_ai_enabled", return_value=True):
            for fn in (s.web_search, s.web_search_with_context):
                with TestCase().assertRaises(Unsupported):
                    await fn("fixture")
        for fn, fields in ((h.fetch_json_get, {"params": {}}), (h.fetch_json_post, {"json_body": {}})):
            with TestCase().assertRaises(Unsupported):
                await fn("https://example.invalid", timeout=1, headers={}, **fields, **ERRORS)
        with TestCase().assertRaises(Unsupported):
            await s._invoke_provider("AnySearch", "fixture", 1)
    return dict(inputs=inputs(h, normalize_published_date), attempts=await attempts(h), policy=await policy(s),
                dispatch=await dispatch(s), httpx2=await classify_http_error(h))


async def exercise(side, worker):
    sys.addaudithook(offline)
    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
        return await check(False)
    sys.path.insert(0, str(worker))
    from plugin_runtime import PluginRuntime
    from sayu_compat import install
    from port_errors import Unsupported

    data = Path.cwd() / "data"
    install("fixture", "", data)
    runtime = PluginRuntime(data)
    runtime.install(Path.cwd(), "fixture")
    try:
        result = await check(True)
        from gsuid_core.ai_core.web_search import search
    finally:
        await runtime.stop()
    with TestCase().assertRaises(Unsupported):
        search._note_provider_err("A")
    return result


if __name__ == "__main__":
    compare(__file__, exercise, __doc__, optional={"httpx2": ("httpx2", "unavailable")})
