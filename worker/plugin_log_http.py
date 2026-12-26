"""Anonymous HTTP metrics for a generation's explicitly managed ASGI calls."""

import asyncio
import time
from uuid import uuid4

from plugin_messages import HttpTraceContext
from port_errors import Unsupported
from service_settings import _grant


def declared_routes(app):
    """Use effective prefixes for both flattened and nested FastAPI routers."""
    from fastapi import routing

    if hasattr(routing, "iter_route_contexts"):
        return routing.iter_route_contexts(app.routes)
    return iter(app.routes)


def _route(port, scope):
    """Only the declared template may enter the trace, never a path parameter."""
    app = vars(port._trace.generation).get("app")
    if app is None:
        return None
    method = str(scope.get("method", "GET")).upper()
    path = port.norm_http_path(str(scope.get("path", "/")))
    if not port.is_api_http_path(path) or port.is_http_trace_excluded(path, method):
        return None
    for route in declared_routes(app):
        pattern = getattr(route, "path_regex", None)
        if pattern and method in (getattr(route, "methods", None) or ()) and pattern.fullmatch(path):
            return method, route.path
    return None


def build_middleware(port):
    trace = port._trace
    log = trace.module

    class HttpTraceMiddleware:
        def __init__(self, app):
            trace.check_generation()
            self.app = app

        async def __call__(self, scope, receive, send):
            trace.check_generation()
            grant = _grant.get()
            if scope["type"] != "http" or not grant or not grant.writable:
                return await self.app(scope, receive, send)
            try:
                state = trace.check_active()
            except Unsupported:
                # Ordinary plugin calls do not acquire management authority.
                return await self.app(scope, receive, send)
            route = _route(port, scope)
            if not route or state.http_trace_id:
                return await self.app(scope, receive, send)

            tid = str(uuid4())
            ctx = HttpTraceContext(
                trace_id=tid, short_id=tid[:8], method=route[0], path=route[1],
                start_time=time.perf_counter(), start_ts=time.time(), content_length=None,
                client_ip="", user_id=None, user_name=None, query_redacted="", client_request_id=None,
            )
            collector = log.http_trace_collector
            collector.start_trace(ctx)
            live = state.collectors[collector.cls]
            log.bind_http_trace_context(ctx)
            status = 500
            disconnected = finished = closed = False
            owner = asyncio.current_task()

            def check():
                if closed or _grant.get() is not grant:
                    raise Unsupported("HTTP trace callback outside the request")
                trace.check_active()

            def finish(code):
                nonlocal finished
                # Some ASGI implementations send responses in a child task.
                # Only the original task may access its collector.
                if finished or asyncio.current_task() is not owner:
                    return
                finished = True
                try:
                    trace.check_active(state)
                    collector.finalize_trace(tid, code)
                except BaseException:
                    # An expired grant or a cancelling task must not write
                    # the archive, or leave a bucket if the caller recovers.
                    live._drop(tid)
                    raise
                finally:
                    state.http_trace_id = None

            async def receive_wrapper():
                nonlocal disconnected
                check()
                message = await receive()
                check()
                if message["type"] == "http.disconnect":
                    disconnected = True
                return message

            async def send_wrapper(message):
                nonlocal status
                check()
                if message["type"] == "http.response.start":
                    status = int(message["status"])
                    message = port._with_trace_header(message, tid)
                    if port._is_event_stream(message):
                        finish(499 if disconnected else status)
                await send(message)
                check()
                if message["type"] == "http.response.body" and not message.get("more_body"):
                    finish(499 if disconnected else status)

            try:
                await self.app(scope, receive_wrapper, send_wrapper)
            except asyncio.CancelledError:
                disconnected = True
                raise
            except BaseException:
                status = 500
                raise
            finally:
                closed = True
                finish(499 if disconnected else status)

    HttpTraceMiddleware.__module__ = port.__name__
    HttpTraceMiddleware.__qualname__ = "HttpTraceMiddleware"
    return HttpTraceMiddleware
