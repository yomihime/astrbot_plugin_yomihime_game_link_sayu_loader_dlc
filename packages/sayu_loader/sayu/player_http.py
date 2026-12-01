"""Serve a fixed player GET through the host's bound credential-aware service."""

import base64
from email.message import Message
import re

from .. import _api_v2 as ygl
from .player_sources import MAX_BODY, ROUTES, SOURCES, matches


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

    async def reply(self, frame):
        if set(frame) != {
            "player_get",
            "invocation",
            "seq",
            "account_id",
            "role_id",
            "region",
            "credential_sha256",
        }:
            raise ValueError("invalid player read frame")
        source = frame["player_get"]
        seq = frame["seq"]
        account, role, region = frame["account_id"], frame["role_id"], frame["region"]
        digest = frame["credential_sha256"]
        if (
            frame["invocation"] != self.nonce
            or type(seq) is not int
            or seq != self.sequence + 1
            or type(source) is not str
            or type(digest) is not str
            or not re.fullmatch("[0-9a-f]{64}", digest)
            or not matches(self.module, source, account, role, region)
        ):
            raise ValueError("unapproved player read frame")
        self.sequence = seq
        result = {"source": source, "invocation": self.nonce, "seq": seq}
        rejected = {**result, "error": "player_read_unavailable"}
        expectation = getattr(ygl, "PlayerReadExpectation", None)
        fetch = getattr(self.http, "fetch_player", None)
        if expectation is None or fetch is None:
            return rejected
        host, path, territory, _ = ROUTES[self.module, source]
        failed = {**result, "error": "upstream_error"}
        try:
            pending = fetch(
                ygl.HttpRequest(SOURCES[territory], path),
                expected=expectation(
                    account_id=account,
                    credential_sha256=digest,
                    role_id=role,
                    region=region,
                ),
            )
        except TypeError:
            # Older hosts exposed a fetch_player overload without compare-only identity.
            return rejected
        try:
            response = await pending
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
        return {**result, "body": base64.b64encode(response.body).decode("ascii")}
