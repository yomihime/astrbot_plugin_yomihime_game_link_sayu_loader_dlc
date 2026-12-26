"""One in-process ASGI application per plugin generation; the worker opens no listener."""

from contextlib import asynccontextmanager
from importlib import import_module
import os
from pathlib import Path
import sys
from threading import RLock

from port_errors import Unsupported


def install_app_life(package):
    core = sys.modules["gsuid_core"]
    ports = str(Path(__file__).parent / "lifecycle_ports")
    if ports not in core.__path__:
        core.__path__.append(ports)
    sys.modules.pop("gsuid_core.web_cors_middleware", None)
    module = package("gsuid_core.app_life")
    alias = package("gsuid_core.web_app")
    lock = RLock()
    module.retired = False
    openapi = os.getenv("GSUID_ENABLE_OPENAPI", "").lower() in ("1", "true", "yes")

    def check():
        if module.retired or sys.modules.get(module.__name__) is not module:
            raise Unsupported("ASGI application belongs to a stopped generation")

    @asynccontextmanager
    async def lifespan(app):
        """Enter this generation's real hook and scheduler lifetime exactly once."""
        check()
        controller = vars(module).get("_lifecycle")
        if controller is None or app is not vars(module).get("app"):
            raise Unsupported("application does not belong to this generation")
        async with controller():
            yield

    lifespan.__module__, lifespan.__qualname__ = module.__name__, "lifespan"
    module.lifespan = lifespan

    class Generation:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            check()
            return await self.app(scope, receive, send)

    def resolve(name):
        if name != "app":
            raise AttributeError(name)
        check()
        # Profiles that do not use HTTP routes need no FastAPI dependency.
        from fastapi import FastAPI
        from starlette.middleware.gzip import GZipMiddleware
        from gsuid_core.http_trace_middleware import HttpTraceMiddleware
        from gsuid_core.web_cors_middleware import WebCorsMiddleware

        with lock:
            if "app" not in vars(module):
                app = FastAPI(
                    docs_url="/docs" if openapi else None,
                    redoc_url="/redoc" if openapi else None,
                    openapi_url="/openapi.json" if openapi else None,
                )
                app.add_middleware(HttpTraceMiddleware)
                app.add_middleware(GZipMiddleware, minimum_size=500, compresslevel=6)
                app.add_middleware(WebCorsMiddleware)
                app.add_middleware(Generation)
                module.app = alias.app = app
            return module.app

    # The framework exports these objects from app_life. Resolve them only
    # after their owning modules have been installed for this generation.
    exports = {
        "t": "gsuid_core.i18n",
        "logger": "gsuid_core.logger",
        "clean_trace_collector": "gsuid_core.logger",
        "is_ai_enabled": "gsuid_core.ai_core.gate",
        "HttpTraceMiddleware": "gsuid_core.http_trace_middleware",
        "WebCorsMiddleware": "gsuid_core.web_cors_middleware",
        "GZipMiddleware": "starlette.middleware.gzip",
        "FastAPI": "fastapi",
    }

    def lookup(name):
        if name in exports:
            check()
            return getattr(import_module(exports[name]), name)
        return resolve(name)

    module.__getattr__ = lookup
    module.__dir__ = lambda: sorted({*vars(module), *exports, "app"})
    alias.__getattr__ = resolve
