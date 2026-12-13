"""Translate the approved owner form at the original aiohttp request boundary."""

import asyncio
import hashlib
from ipaddress import ip_address
import json
import re
import time
from contextlib import contextmanager
from player_sources import (
    FORM_AGENT,
    FORM_CHOICES,
    FORM_HOST,
    FORM_MODULE,
    FORM_PARAMETER,
    FORM_PATH,
    FORM_SOURCE,
    FORM_TYPE,
    ROLE_SESSION_PATH,
    role_session_target,
    OWNER_FORMS,
    OWNER_FORM_URLS,
)
from port_errors import Unsupported


def _valid_device(value):
    return (
        type(value) is str
        and len(value) in (32, 36, 40)
        and re.fullmatch(r"[a-zA-Z0-9:_.-]+", value) is not None
    )


def _valid_metadata(value):
    if type(value) is not str or not value.endswith(", " + FORM_AGENT):
        return False
    address = value.removesuffix(", " + FORM_AGENT)
    try:
        return "%" not in address and str(ip_address(address)) == address
    except ValueError:
        return False


def _owner_arguments(spec, headers, form):
    from player_http import MissingPlayerAuthority

    role = form.get("roleId")
    region = form.get("serverId")
    expected = dict(spec.constants)
    if spec.role_scoped:
        if not role_session_target(role, region):
            raise MissingPlayerAuthority()
        expected.update(roleId=role, serverId=region)
    # aiohttp form-encodes integer and decimal-string values identically.
    if set(form) != set(expected) or any(
        type(form[k]) not in (str, int) or str(form[k]) != v for k, v in expected.items()
    ):
        raise MissingPlayerAuthority()
    token = headers.get("token")
    client = headers["devCode"]
    device = headers.get("did", client)
    session = headers.get("b-at")
    if not _valid_device(device) or (
        "token" in headers
        and (
            type(token) is not str
            or not re.fullmatch(r"[a-zA-Z0-9._~+=/-]{16,1024}", token)
        )
    ):
        raise MissingPlayerAuthority()
    if spec.role_scoped:
        if (
            not _valid_metadata(client)
            or type(session) is not str
            or not re.fullmatch(r"[a-zA-Z0-9._~+=/-]{16,2048}", session)
        ):
            raise MissingPlayerAuthority()
    elif headers["version"] != "3.5.0":
        raise MissingPlayerAuthority()
    return (
        role,
        region,
        ["player-resource-form-v1", spec.path, token, device, client, session],
    )


def _issued_value(body):
    def unambiguous(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError("duplicate session response field")
        return data

    try:
        envelope = json.loads(body.decode("utf8"), object_pairs_hook=unambiguous)
        if (
            type(envelope) is not dict
            or type(envelope.get("code")) is not int
            or envelope["code"] not in (0, 200)
        ):
            return None
        payload = envelope.get("data")
        if type(payload) is str:
            payload = json.loads(payload, object_pairs_hook=unambiguous)
        value = payload.get("accessToken") if type(payload) is dict else None
        if type(value) is str and re.fullmatch(r"[a-zA-Z0-9._~+=/-]{1,4096}", value):
            return value
    except (ValueError, RecursionError):
        pass
    return None


@contextmanager
def form_client():
    import aiohttp
    from multidict import CIMultiDict, CIMultiDictProxy
    from yarl import URL
    from player_http import read_form, request_role_session, request_owner_form
    from plugin_orm_receipts import issuance_scope

    previous = aiohttp.ClientSession._request

    async def request(session, method, str_or_url, **options):
        from player_http import MissingPlayerAuthority, has_player_lease

        url = URL(str_or_url)
        if url.host != FORM_HOST:
            return await previous(session, method, str_or_url, **options)
        headers = CIMultiDict(options.get("headers") or {})
        target = str(url)
        resource = OWNER_FORM_URLS.get(target)
        issuing = target == "https://" + FORM_HOST + ROLE_SESSION_PATH
        if (
            resource is None
            and not issuing
            and target != "https://" + FORM_HOST + FORM_PATH
        ):
            if any(headers.get(k) for k in ("token", "b-at", "did", "devCode")):
                raise Unsupported(
                    "publisher private request outside approved operations"
                )
            return await previous(session, method, str_or_url, **options)
        if resource is None and not issuing and not has_player_lease():
            raise MissingPlayerAuthority()

        names = ("token", "devCode")
        if resource is not None:
            names = OWNER_FORMS[resource].headers
        elif issuing:
            names = ("token", "did", "b-at", "devCode")
        params = options.get("params")
        form = options.get("data")
        timeout = options.get("timeout")
        if (
            method != "POST"
            or set(options) - {"data", "headers", "json", "params", "proxy", "timeout"}
            or params is not None
            or options.get("json") is not None
            or options.get("proxy") is not None
            or type(timeout) is not aiohttp.ClientTimeout
            or timeout != aiohttp.ClientTimeout(total=10)
            or session.headers
            or session.auth
            or session.cookie_jar.filter_cookies(url)
            or session.trust_env
            or type(form) is not dict
            or sorted(k.lower() for k in headers)
            != sorted(
                k.lower() for k in (*names, "Content-Type", "User-Agent", "source")
            )
            or headers["Content-Type"] != FORM_TYPE
            or headers["User-Agent"] != FORM_AGENT
            or headers["source"] != "ios"
        ):
            raise MissingPlayerAuthority()
        if resource is not None:
            role, region, material = _owner_arguments(
                OWNER_FORMS[resource], headers, form
            )
        else:
            token, device = headers["token"], headers["did" if issuing else "devCode"]
            if (
                type(token) is not str
                or not re.fullmatch(r"[a-zA-Z0-9._~+=/-]{16,1024}", token)
                or not _valid_device(device)
            ):
                raise MissingPlayerAuthority()
        if issuing:
            if (
                set(form) != {"roleId", "serverId"}
                or not role_session_target(form["roleId"], form["serverId"])
                or headers["b-at"] != ""
            ):
                raise MissingPlayerAuthority()
            client = headers["devCode"]
            if not _valid_metadata(client):
                raise MissingPlayerAuthority()
            material = ["player-role-session-v1", token, device, client]
            role, region = form["roleId"], form["serverId"]
        elif resource is None:
            if (
                set(form) != {FORM_PARAMETER}
                or type(form[FORM_PARAMETER]) not in (int, str)
                or str(form[FORM_PARAMETER]) not in FORM_CHOICES
            ):
                raise MissingPlayerAuthority()
            material = ["player-form-v1", token, device]
        digest = hashlib.sha256(
            json.dumps(material, separators=(",", ":")).encode("ascii")
        ).hexdigest()
        deadline_ns = time.monotonic_ns() + 10_000_000_000
        async with asyncio.timeout(timeout.total):
            if resource is not None:
                body, mime = await request_owner_form(
                    resource, role, region, digest, deadline_ns
                )
            elif issuing:
                body, mime = await request_role_session(
                    role, region, digest, deadline_ns
                )
                value = _issued_value(body)
                if value is not None:
                    issue(
                        role=role,
                        region=region,
                        token=token,
                        device=device,
                        bat=value,
                    )
            else:
                body, mime = await read_form(
                    FORM_MODULE,
                    FORM_SOURCE,
                    str(form[FORM_PARAMETER]),
                    digest,
                    deadline_ns,
                )
        # Real aiohttp response decoding, release, and request-context semantics.
        req = aiohttp.ClientRequest(
            method, url, loop=asyncio.get_running_loop(), session=session
        )
        response = aiohttp.ClientResponse(
            method,
            url,
            writer=None,
            continue100=None,
            timer=None,
            request_info=req.request_info,
            traces=[],
            loop=asyncio.get_running_loop(),
            session=session,
        )
        response.status = 200
        response.reason = "OK"
        response._headers = CIMultiDictProxy(CIMultiDict({"Content-Type": mime}))
        response._raw_headers = ((b"Content-Type", mime.encode("ascii")),)
        # The SDK contract exposes complete JSON, so callers can use ordinary
        # ClientResponse.json/text/read or iterate its in-memory content stream.
        from aiohttp.base_protocol import BaseProtocol

        protocol = BaseProtocol(asyncio.get_running_loop())
        stream = aiohttp.StreamReader(protocol, limit=max(65536, len(body) + 1))
        stream.feed_data(body)
        stream.feed_eof()
        response.content = stream
        return response

    with issuance_scope() as issue:
        aiohttp.ClientSession._request = request
        try:
            yield
        finally:
            aiohttp.ClientSession._request = previous
