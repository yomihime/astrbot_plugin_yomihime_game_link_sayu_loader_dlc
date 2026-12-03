"""Fail default HTTPX requests before the offline worker allocates network pools."""

from contextlib import contextmanager


@contextmanager
def offline_httpx():
    import httpx
    from httpx import _client

    class OfflineTransport(httpx.BaseTransport, httpx.AsyncBaseTransport):
        def __init__(self, **options):
            # No socket, TLS context or proxy pool is needed to report an offline request.
            pass

        def handle_request(self, request):
            raise httpx.ConnectError("network disabled for this test profile", request=request)

        async def handle_async_request(self, request):
            return self.handle_request(request)

    # The pinned HTTPX client uses these two factories for its default and proxy
    # connections. Explicit transports (including local mounts) remain caller-owned.
    sync, asynchronous = _client.HTTPTransport, _client.AsyncHTTPTransport
    _client.HTTPTransport = _client.AsyncHTTPTransport = OfflineTransport
    try:
        yield
    finally:
        _client.HTTPTransport, _client.AsyncHTTPTransport = sync, asynchronous
