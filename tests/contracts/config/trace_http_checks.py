"""Exercise the public HTTP trace middleware without a client or listener."""

import asyncio


def _filters():
    from gsuid_core import http_trace_middleware as trace

    paths = ["", "/api///", "/apiary", "/api/logs/one", "/api/logstuff", "/api/v1/agent/chat/stream/text",
             "/api/image/a", "/api/persona/sample/avatar", "/api/system/health", "/api/probe/test",
             "/api/mcp/call", "/mcp", "/api/brand", "/api/auth/me"]
    results = {}
    for value in paths:
        path = trace.norm_http_path(value)
        results[value] = (path, trace.is_api_http_path(path), trace.is_http_trace_excluded(path),
                          trace.is_http_trace_excluded(path, "POST"))
    assert results["/api/mcp/call"][-1] and results["/api/brand"][-2:] == (True, False)
    assert len(trace.norm_http_path("/api/" + "x" * 2048)) == 2048
    query = trace.redact_query_string(b"page=2&api_key=fixture&CODE=fixture&blank=&page=3&token=fixture")
    preview = trace.preview_response_body(b'[{"api_key":"fixture","test":"visible"}]')
    assert "fixture" not in query + preview and "visible" in preview
    assert trace.preview_response_body(b"x" * 4097) == "x" * 4096 + "…"
    return dict(paths=results, query=query, preview=preview)


async def middleware_checks():
    from gsuid_core import http_trace_archive as archive, http_trace_middleware as trace, logger

    result = _filters()
    collector = logger.http_trace_collector
    for case, status in (("ok", 201), ("disconnect", 499), ("stream", 201), ("error", 500), ("cancel", 499)):
        sent = []
        scope = dict(type="http", path="/api/probe/sample", method="GET", headers=[])

        async def receive():
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        async def app(request, receive, send):
            nonlocal tid
            assert request is scope
            tid, = collector.get_active_traces()
            logger.logger.error("local")
            if case == "cancel":
                raise asyncio.CancelledError
            if case == "error":
                raise ValueError("fixture")
            if case == "disconnect":
                await receive()
            headers = [(b"content-type", b"text/event-stream")] if case == "stream" else []
            await send(dict(type="http.response.start", status=201, headers=headers))
            assert ("stream" == case) == (not collector.get_active_traces())
            await send(dict(type="http.response.body", body=b"", more_body=True))
            await send(dict(type="http.response.body", body=b""))

        tid = None
        try:
            await trace.HttpTraceMiddleware(app)(scope, receive, send)
        except asyncio.CancelledError:
            assert case == "cancel"
        except ValueError:
            assert case == "error"
        else:
            assert case not in {"cancel", "error"}
            assert dict(sent[0]["headers"])[b"x-http-trace-id"].decode() == tid
        assert not collector.get_active_traces()
        archive.flush_http_trace_writes()
        row = archive.get_http_trace_from_jsonl(tid)
        assert row["status_code"] == status and row["error_count"] == 1
        result[case] = {k: row[k] for k in ("status", "method", "status_code", "log_count", "error_count")}
    return result


async def check_middleware_boundaries():
    import httpx
    from gsuid_core import http_trace_archive as archive, http_trace_middleware as trace
    from gsuid_core.app_life import app as plugin_app
    from plugin_bindings import binding_scope
    from port_errors import Unsupported
    from service_settings import management_scope

    forwarded = []
    kept = []
    scope = dict(type="http", path="/api/probe/sensitive", method="GET", query_string=b"value=sensitive",
                 headers=[(b"x-request-id", b"sensitive"), (b"content-length", b"5")])
    start = dict(type="http.response.start", status=200, headers=[(b"content-type", b"text/plain")])

    async def app(request, receive, send):
        kept.append(send)
        await send(start)
        await send(dict(type="http.response.body", body=b"sensitive"))

    async def capture(message):
        forwarded.append(message)

    middleware = trace.HttpTraceMiddleware(app)
    for grant in (management_scope(), management_scope(writable=True)):
        with grant:
            for path in ("/outside", "/api/not-declared", "/api/logs", "/api/mcp"):
                await middleware(dict(scope, path=path), None, capture)
                assert forwarded[-2] is start
    await middleware(scope, None, capture)
    assert forwarded[-2] is start
    transport = httpx.ASGITransport(app=plugin_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", trust_env=False) as client:
        target = "/api/probe/sensitive?field=sensitive"
        for grant in (management_scope(), management_scope(writable=True)):
            with grant, binding_scope("actor", "local", True):
                reply = await client.get(target)
                assert reply.json() == {"echo": "sensitive"} and "x-http-trace-id" not in reply.headers
        with management_scope(writable=True):
            reply = await client.get(target, headers={"x-request-id": "sensitive"})
            assert reply.json() == {"echo": "sensitive"}
            row = archive.get_http_trace_from_jsonl(reply.headers["x-http-trace-id"])
            assert "sensitive" not in repr(row) and row["path"] == "/api/probe/{item}"
            assert row["status_code"] == 200
    with management_scope(writable=True):
        await middleware(scope, None, capture)
        tid = dict(forwarded[-2]["headers"])[b"x-http-trace-id"].decode()
        row = archive.get_http_trace_from_jsonl(tid)
        assert "sensitive" not in repr(row) and row["path"] == "/api/probe/{item}"
        assert not any(row.get(k) for k in ("response_preview", "response_content_type", "content_length"))
        try:
            await kept[-1](start)
        except Unsupported:
            pass
        else:
            raise AssertionError("retained an ASGI callback after completion")

        async def cancelled_request():
            from gsuid_core.logger import http_trace_collector

            async def cancel(request, receive, send):
                asyncio.current_task().cancel()
                await asyncio.sleep(0)

            try:
                await trace.HttpTraceMiddleware(cancel)(scope, None, capture)
            except asyncio.CancelledError:
                asyncio.current_task().uncancel()
                assert not http_trace_collector.get_active_traces()
                return
            raise AssertionError("cancelled request swallowed")

        await asyncio.create_task(cancelled_request())

    async def stale():
        try:
            await middleware(scope, None, capture)
        except Unsupported:
            pass
        else:
            raise AssertionError("retired ASGI middleware forwarded a request")
        try:
            trace.is_api_http_path("/api")
        except Unsupported:
            return
        raise AssertionError("retired trace helper accepted input")

    return stale
