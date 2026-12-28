"""Provider objects can be prepared offline. The host owns all model I/O."""

from pathlib import Path

from port_errors import Unsupported


def require_local_model():
    from gsuid_core import ai_core
    from gsuid_core.ai_core.gate import AIDisabledError, is_ai_enabled

    ai_core.check_active()
    if not is_ai_enabled():
        raise AIDisabledError("llm_model")
    if not ai_core.local_tools:
        raise Unsupported("model preparation requires offline local tools")


def offline_transport(http):
    """Use the SDK's actual client and request hooks without a network pool."""
    require_local_model()

    class Transport(http.AsyncBaseTransport):
        async def handle_async_request(self, request):
            raise Unsupported("model requests require a host transport")

    return Transport()


def probe_client(*, timeout, follow_redirects):
    """Give the provider SDK an isolated, non-networked discovery client."""
    require_local_model()
    import httpx2

    return httpx2.AsyncClient(
        timeout=timeout,
        follow_redirects=follow_redirects,
        trust_env=False,
        transport=offline_transport(httpx2),
    )


def vertex_file(value):
    from gsuid_core.ai_core.resource import VERTEX_CONFIGS_PATH

    require_local_model()
    root = Path(VERTEX_CONFIGS_PATH)
    path = root / value
    if (
        path.drive.startswith("\\\\")
        or not path.is_relative_to(root)
        or ".." in path.parts
        or root.resolve() != root
        or path.resolve() != path
        or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1))
    ):
        raise Unsupported("expected a private Vertex configuration file")
    return path
