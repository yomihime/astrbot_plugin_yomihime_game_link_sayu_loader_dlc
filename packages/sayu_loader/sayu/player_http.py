"""Serve a fixed player GET through the host's bound credential-aware service."""

import asyncio
import base64
import time
from email.message import Message
import re

from .. import _api_v2 as ygl
from .player_sources import (
    MAX_BODY,
    ROUTES,
    SOURCES,
    matches,
    FORM_HOST,
    FORM_PATH,
    FORM_SOURCE,
    FORM_MODULE,
    FORM_CHOICES,
    ROLE_SESSION_PATH,
    role_session_target,
)


def complete_json(headers):
    media = Message()
    for name, value in headers.items():
        if name.lower() == "content-range":
            return False
        if name.lower() == "content-type":
            media["Content-Type"] = value
    kind = media.get_content_type()
    return (
        len(media.get_all("Content-Type", [])) == 1
        and kind.startswith("application/")
        and (kind == "application/json" or kind.endswith("+json"))
        and media.get_content_charset("utf-8") in ("utf-8", "utf8")
    )


class PlayerReads:
    def __init__(self, module, nonce, http):
        self.module = module
        self.nonce = nonce
        self.http = http
        self.sequence = 0
        self.pending_sessions = set()

    async def reply(self, frame):
        session = "role_session" in frame
        form = "player_form" in frame or session
        keys = {"invocation", "seq", "credential_sha256"}
        if session:
            operation = "role_session"
            keys.update((operation, "role_id", "region", "deadline_ns"))
        elif form:
            operation = "player_form"
            keys.update((operation, "choice", "deadline_ns"))
        else:
            operation = "player_get"
            keys.update((operation, "account_id", "role_id", "region"))
        if set(frame) != keys:
            raise ValueError("invalid player read frame")
        source = frame[operation]
        seq, digest = frame["seq"], frame["credential_sha256"]
        if (
            frame["invocation"] != self.nonce
            or type(seq) is not int
            or seq != self.sequence + 1
            or type(source) is not str
            or type(digest) is not str
            or not re.fullmatch("[0-9a-f]{64}", digest)
        ):
            raise ValueError("unapproved player read frame")
        if form:
            deadline = frame["deadline_ns"]
            if type(deadline) is not int or not 0 < deadline < 2**63:
                raise ValueError("invalid form deadline")
            if self.module != FORM_MODULE or source != FORM_SOURCE:
                raise ValueError("unapproved player form")
            host, path = FORM_HOST, FORM_PATH
            source_id = FORM_SOURCE
            if session:
                role, region = frame["role_id"], frame["region"]
                if not role_session_target(role, region):
                    raise ValueError("invalid session target")
                path = ROLE_SESSION_PATH
                compare = {"account_id": None, "role_id": role, "region": region}
            else:
                choice = frame["choice"]
                if type(choice) is not str or choice not in FORM_CHOICES:
                    raise ValueError("unapproved player form choice")
                compare = {"account_id": None, "form_choice": choice}
        else:
            account, role, region = (
                frame["account_id"],
                frame["role_id"],
                frame["region"],
            )
            if not matches(self.module, source, account, role, region):
                raise ValueError("unapproved player read")
            host, path, territory, _ = ROUTES[self.module, source]
            source_id = SOURCES[territory]
            compare = {"account_id": account, "role_id": role, "region": region}
        self.sequence = seq
        result = {"source": source, "invocation": self.nonce, "seq": seq}
        rejected = {**result, "error": "player_read_unavailable"}
        expectation = getattr(ygl, "PlayerReadExpectation", None)
        fetch = getattr(self.http, "fetch_player", None)
        if expectation is None or fetch is None:
            return rejected
        if form:
            remaining = min(10.0, (deadline - time.monotonic_ns()) / 1e9)
            if remaining <= 0:
                return {**result, "error": "timeout"}
        failed = {**result, "error": "upstream_error"}
        if session:
            # The original client retries transport errors. A lost response
            # cannot establish whether the issuer already created the session.
            target = role, region
            if target in self.pending_sessions:
                return failed
            self.pending_sessions.add(target)
        try:
            pending = fetch(
                ygl.HttpRequest(source_id, path, "POST" if form else "GET"),
                expected=expectation(credential_sha256=digest, **compare),
            )
        except TypeError:
            # Older hosts exposed a fetch_player overload without compare-only identity.
            return rejected
        try:
            if form:
                async with asyncio.timeout(remaining):
                    response = await pending
            else:
                response = await pending
        except TimeoutError:
            return {**result, "error": "timeout"}
        except ygl.SourceHttpError as exc:
            if exc.code in {
                "credentials_unavailable",
                "source_not_declared",
                "request_rejected",
            }:
                return rejected
            return failed
        except (
            ygl.AccessDenied,
            ygl.ServiceUnavailable,
            ygl.InvalidInvocation,
        ):
            return rejected
        if (
            response.status_code != 200
            or response.final_url != f"https://{host}{path}"
            or not complete_json(response.headers)
            or type(response.body) is not bytes
            or len(response.body) > MAX_BODY
        ):
            return failed
        if form:
            mime = next(
                v for k, v in response.headers.items() if k.lower() == "content-type"
            )
            if (
                not mime.isascii()
                or len(mime) > 128
                or any(ord(c) < 32 or ord(c) > 126 for c in mime)
            ):
                return failed
            result["mime"] = mime
        if session:
            # A later explicit call may renew again after a complete reply.
            # Malformed bodies may cause the native client to retry decoding.
            import json

            try:
                envelope = json.loads(response.body.decode("utf8"))
            except (ValueError, RecursionError):
                return failed
            if (
                type(envelope) is dict
                and type(envelope.get("code")) is int
                and type(envelope.get("msg", "")) is str
            ):
                self.pending_sessions.discard(target)
        return {**result, "body": base64.b64encode(response.body).decode("ascii")}
