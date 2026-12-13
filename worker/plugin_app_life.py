"""One in-process ASGI application per plugin generation; the worker opens no listener."""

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

    def check():
        if module.retired or sys.modules.get(module.__name__) is not module:
            raise Unsupported("ASGI application belongs to a stopped generation")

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
        from gsuid_core.web_cors_middleware import WebCorsMiddleware

        with lock:
            if "app" not in vars(module):
                app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
                app.add_middleware(GZipMiddleware, minimum_size=500, compresslevel=6)
                app.add_middleware(WebCorsMiddleware)
                app.add_middleware(Generation)
                module.app = alias.app = app
            return module.app

    module.__getattr__ = alias.__getattr__ = resolve
