"""Bounded GET transport and safe diagnostics for the owner and public BBS APIs."""

import json


class _ConnectionNotEstablished(Exception):
    """The transport could not resolve or connect before sending the GET."""


def _known_unconnected(exc):
    import errno
    import socket

    # Only a concrete pre-connect OS cause is sufficient. A bare client error,
    # policy rejection, TLS failure or timeout gives us no retry authority.
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, (ConnectionRefusedError, socket.gaierror)) or (
            type(exc) is OSError
            and exc.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH)
        ):
            return True
        if isinstance(exc, (PermissionError, TimeoutError)):
            break
        exc = exc.__cause__
    return False


async def _read_response(url, headers, params, timeout=300, *, owner=False):
    from httpx2 import AsyncClient, ConnectError, TransportError

    async with AsyncClient(
        follow_redirects=False, trust_env=False, timeout=timeout
    ) as client:
        received_headers = False
        try:
            async with client.stream(
                "GET", url, headers=headers, params=params
            ) as response:
                received_headers = True
                media = (
                    response.headers.get("Content-Type", "")
                    .partition(";")[0]
                    .strip()
                    .lower()
                )
                complete_json = (
                    response.status_code == 200
                    and "Content-Range" not in response.headers
                    and (
                        media == "application/json"
                        or (
                            media.startswith("application/") and media.endswith("+json")
                        )
                    )
                    and (response.encoding or "utf-8").lower() in ("utf-8", "utf8")
                )
                raw = bytearray()
                async for part in response.aiter_bytes(chunk_size=65536):
                    if len(raw) + len(part) > 8 * 1024 * 1024:
                        raise ValueError("account API response exceeds size limit")
                    raw.extend(part)
        except TransportError as exc:
            if not owner:
                raise
            if (
                isinstance(exc, ConnectError)
                and not received_headers
                and _known_unconnected(exc)
            ):
                raise _ConnectionNotEstablished from None
            raise type(exc)("account transport unavailable") from None
        except (PermissionError, TimeoutError) as exc:
            if not owner:
                raise
            raise type(exc)("account transport unavailable") from None
    return (complete_json, raw) if owner else raw


def _response_error_detail(exc):
    # A completed body failed local JSON parsing. Only disclose
    # parser coordinates and reviewed constant diagnostics.
    detail = "invalid JSON response"
    if isinstance(exc, json.JSONDecodeError) and exc.msg in (
        "Expecting value",
        "Expecting property name enclosed in double quotes",
        "Expecting ':' delimiter",
        "Expecting ',' delimiter",
        "Extra data",
        "Unterminated string starting at",
    ):
        detail = f"{exc.msg}: line {exc.lineno} column {exc.colno} (char {exc.pos})"
    return detail
