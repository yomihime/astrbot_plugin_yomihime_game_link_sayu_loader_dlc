"""Serve a fixed player GET through the host's bound credential-aware service."""

import asyncio
import base64
import json
import time
from email.message import Message
import re
import secrets

from .. import _api_v2 as ygl
from .player_sources import (
    MAX_BODY,
    ROUTES,
    SOURCES,
    ROLE_COOKIES,
    ROLE_DEVICE,
    ROLE_PROFILE,
    ROLE_SESSIONS,
    valid_role_session,
    CALCULATOR_SOURCES,
    DIRECT_ROLE_GETS,
    FIXED_GETS,
    matches,
    role_arguments,
    role_body,
    ROLE_JSON,
    FORM_HOST,
    FORM_PATH,
    FORM_SOURCE,
    FORM_MODULE,
    FORM_CHOICES,
    ROLE_SESSION_PATH,
    role_session_target,
    OWNER_FORMS,
    REQUIRED_APPLICATION_READS,
    APPLICATION_READS,
    player_policies,
    resource_policy,
    REFERENCE_KINDS,
    DEVICE_OPERATIONS,
    valid_device_result,
    digits,
    ACCOUNT_PROJECTIONS, valid_account_tokens,
    GAME_SESSION,
    valid_game_session,
    valid_exchange_result,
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
    def __init__(self, module, nonce, http, *, policies=(), receipts=None):
        self.module = module
        self.declared = policies
        self.nonce = nonce
        self.http = http
        self.sequence = 0
        self.pending_sessions = set()
        self._reads = {} if receipts is None else receipts

    @property
    def policies(self):
        return player_policies(self.module, self.declared)

    async def _exchange_reference(self, frame, source, digest, seq):
        kind, account = frame["kind"], frame["account_id"]
        fields = "projection" in frame
        role_profile = frame.get("projection") == ROLE_PROFILE
        profile = frame.get("projection") == GAME_SESSION or role_profile
        device = kind in DEVICE_OPERATIONS
        standalone = source == ROLE_DEVICE and kind == "device_initialize" and not fields
        if (
            not self.policies
            or (not standalone and source not in SOURCES.values() and not (
                role_profile or source in ROLE_COOKIES.values() and "sayugs" in self.policies and kind == "cookie" and not fields
            ))
            or type(kind) is not str
            or (not standalone and (source != SOURCES["cn"] if device else kind not in REFERENCE_KINDS))
            or not digits(account)
            or (profile and kind != "session")
            or (role_profile and (
                "sayugs" not in self.policies or source not in ROLE_SESSIONS.values() or not digits(frame.get("role_id"))
            ))
            or (profile and not role_profile and source != SOURCES["cn"])
            or (fields and not profile and not any(
                source == SOURCES[territory] and kind == operation and frame["projection"] == name
                for (territory, operation), name in ACCOUNT_PROJECTIONS.items()
            ))
        ):
            raise ValueError("unapproved issuer reference request")
        self.sequence = seq
        result = {"source": source, "invocation": self.nonce, "seq": seq}
        denied = {**result, "error": "player_read_unavailable"}
        if device:
            exchange = getattr(self.http, "exchange_player_device", None)
            result_type = getattr(ygl, "PlayerDeviceResult", None)
        elif fields:
            exchange = getattr(self.http, "exchange_player_fields", None)
            result_type = getattr(ygl, "PlayerExchangeFieldsResult", None)
        else:
            exchange = getattr(self.http, "exchange_player_reference", None)
            result_type = getattr(ygl, "PlayerExchangeResult", None)
        if exchange is None or result_type is None:
            return denied
        if profile and not hasattr(result_type, "profile_json"):
            return denied
        try:
            target = {"stage": kind.removeprefix("device_")} if device else {"kind": kind}
            if profile:
                target["profile_id"] = frame["projection"]
            issued = await exchange(source, account_id=account, input_sha256=digest, **target)
        except (ygl.AccessDenied, ygl.ServiceUnavailable, ygl.InvalidInvocation):
            return denied
        except ygl.SourceHttpError as exc:
            if exc.code in {
                "credentials_unavailable",
                "source_not_declared",
                "request_rejected",
            }:
                return denied
            if exc.code == "outcome_unknown":
                return {**result, "error": "player_exchange_unknown"}
            return {**result, "error": "upstream_error"}
        if type(issued) is not result_type:
            return {**result, "error": "player_exchange_unknown"}
        if device:
            metadata = [issued.fingerprint, issued.device_id, issued.seed_id, issued.seed_time]
            if not valid_device_result(issued.code, metadata):
                return {**result, "error": "player_exchange_unknown"}
            return {**result, "code": issued.code, "metadata": metadata}
        if profile:
            return self._issued_profile(issued, result, account, frame.get("role_id"))
        if fields:
            return self._issued_fields(issued, result, kind, frame["projection"])
        if not valid_exchange_result(kind, issued.code, issued.reference):
            return {**result, "error": "player_exchange_unknown"}
        return {**result, "code": issued.code, "reference": issued.reference}

    @staticmethod
    def _issued_profile(issued, result, account, role=None):
        unknown = {**result, "error": "player_exchange_unknown"}
        if type(issued.code) is not int or type(issued.fields) is not tuple:
            return unknown
        if issued.code != 0:
            if (issued.fields or issued.account_alias is not None or issued.profile_json is not None
                    or not valid_exchange_result("session", issued.code, None)):
                return unknown
            return {**result, "code": issued.code, "fields": None}
        raw = issued.profile_json
        if type(raw) is not str or not raw.isascii() or len(raw) > 2048 or len(issued.fields) != 1:
            return unknown
        field = issued.fields[0]
        if (
            type(field) is not getattr(ygl, "PlayerReferenceField", None)
            or field.purpose != "session" or type(field.version) is not int
            or type(field.reference) is not str
            or field.version != (2 if field.reference.startswith("v2_") else 1)
        ):
            return unknown
        try:
            info = json.loads(raw)
            if type(info) is not dict or json.dumps(info, separators=(",", ":"), sort_keys=True) != raw:
                return unknown
        except (ValueError, RecursionError):
            return unknown
        if role is not None:
            if (issued.account_alias != role or info.pop("role", None) != role
                    or info.pop("subject", None) != account or "authkey" in info):
                return unknown
            data = {**info, "authkey": field.reference}
            if not valid_role_session(data):
                return unknown
            return {**result, "code": 0, "fields": data}
        token = {"token": field.reference}
        if "token_type" in info:
            token["token_type"] = info.pop("token_type")
        if "token_name" in info:
            token["name"] = info.pop("token_name")
        data = {"token": token, "user_info": info}
        if not valid_game_session(data, account) or issued.account_alias != info["mid"]:
            return unknown
        return {**result, "code": 0, "fields": data}

    @staticmethod
    def _issued_fields(issued, result, kind, projection):
        unknown = {**result, "error": "player_exchange_unknown"}
        if getattr(issued, "profile_json", None) is not None:
            return unknown
        if type(issued.code) is not int or type(issued.fields) is not tuple or len(issued.fields) > 3:
            return unknown
        if issued.code != 0:
            if not valid_exchange_result(kind, issued.code, None) or issued.fields or issued.account_alias is not None:
                return unknown
            return {**result, "code": issued.code, "fields": None}
        names = {"cookie": "cookie_token", "session": "session", "login": "ltoken"}
        tokens = {}
        field_type = getattr(ygl, "PlayerReferenceField", None)
        for field in issued.fields:
            if type(field) is not field_type or type(field.purpose) is not str:
                return unknown
            name = names.get(field.purpose)
            if (
                name is None or name in tokens or type(field.reference) is not str
                or type(field.version) is not int
                or field.version != (2 if field.reference.startswith("v2_") else 1)
            ):
                return unknown
            tokens[name] = field.reference
        if issued.account_alias is not None:
            tokens["mid"] = issued.account_alias
        if not valid_account_tokens(tokens, result["source"], kind, projection):
            return unknown
        return {**result, "code": 0, "fields": tokens}

    async def reply(self, frame):
        query = ()
        body = None
        session = "role_session" in frame
        record = "owner_form" in frame
        form = "player_form" in frame or session or record
        keys = {"invocation", "seq", "credential_sha256"}
        if "player_reference" in frame:
            operation = "player_reference"
            keys.update((operation, "kind", "account_id"))
            if "projection" in frame:
                keys.add("projection")
                if frame["projection"] == ROLE_PROFILE:
                    keys.add("role_id")
        elif record:
            operation = "owner_form"
            keys.update((operation, "resource", "role_id", "region", "deadline_ns"))
        elif session:
            operation = "role_session"
            keys.update((operation, "role_id", "region", "deadline_ns"))
        elif form:
            operation = "player_form"
            keys.update((operation, "choice", "deadline_ns"))
        else:
            operation = "player_get"
            keys.update((operation, "account_id", "role_id", "region"))
            if "verify_read" in frame:
                keys.add("verify_read")
            elif "remember" in frame:
                keys.add("remember")
            if "arguments" in frame:
                keys.add("arguments")
            if "role_json" in frame:
                keys.add("role_json")
            if "application_sha256" in frame:
                keys.add("application_sha256")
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
        if operation == "player_reference":
            return await self._exchange_reference(frame, source, digest, seq)
        if form:
            deadline = frame["deadline_ns"]
            if type(deadline) is not int or not 0 < deadline < 2**63:
                raise ValueError("invalid form deadline")
            if self.module != FORM_MODULE or source != FORM_SOURCE:
                raise ValueError("unapproved player form")
            host, path = FORM_HOST, FORM_PATH
            source_id = FORM_SOURCE
            if record:
                resource = frame["resource"]
                spec = OWNER_FORMS.get(resource) if type(resource) is str else None
                role, region = frame["role_id"], frame["region"]
                if spec is None or (
                    spec.role_scoped and not role_session_target(role, region)
                ):
                    raise ValueError("invalid private resource target")
                if not spec.role_scoped and (role is not None or region is not None):
                    raise ValueError("unexpected role for account form")
                path = spec.path
                compare = {"account_id": None, "role_id": role, "region": region}
            elif session:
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
            policy = resource_policy(self.policies, source)
            if policy is None or not matches(policy, source, account, role, region):
                raise ValueError("unapproved player read")
            host, path, territory, kind = ROUTES[policy, source]
            if source in ROLE_JSON:
                fields = role_body(source, frame.get("role_json"))
                # Fixed GET fields are for comparison only. The issuer verifies
                # the host-built JSON, including its independently selected role.
                if source not in FIXED_GETS:
                    body = json.dumps(fields, separators=(",", ":")).encode("ascii")
            elif "role_json" in frame:
                raise ValueError("unexpected player JSON")
            elif kind in ("role", "session"):
                query = role_arguments(source, frame.get("arguments", {}))
            if "arguments" in frame and not query:
                raise ValueError("unexpected player query")
            if (policy, source) in DIRECT_ROLE_GETS:
                source_id = source
            else:
                source_id = CALCULATOR_SOURCES.get(source, SOURCES[territory])
            compare = {"account_id": account, "role_id": role, "region": region}
            if (policy, source) in REQUIRED_APPLICATION_READS and "application_sha256" not in frame:
                raise ValueError("missing application comparison")
            if "application_sha256" in frame:
                application = frame["application_sha256"]
                if (
                    (policy, source) not in APPLICATION_READS
                    or type(application) is not str
                    or not re.fullmatch("[0-9a-f]{64}", application)
                ):
                    raise ValueError("invalid application comparison")
                compare["application_sha256"] = application
        reusable = not form and source not in ROLE_JSON
        if "verify_read" in frame and (
            not reusable or type(frame["verify_read"]) is not str
            or not re.fullmatch("[a-f0-9]{32}", frame["verify_read"])
        ):
            raise ValueError("invalid player read receipt")
        if "remember" in frame and (not reusable or frame["remember"] is not True):
            raise ValueError("invalid player read cache request")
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
            request = ygl.HttpRequest(
                source_id, path, "POST" if form or body is not None else "GET",
                query=query, body=body,
            )
            expected = expectation(credential_sha256=digest, **compare)
            if "verify_read" in frame:
                check = getattr(self.http, "can_reuse_player_read", None)
                if check is None:
                    return rejected
                prior = self._reads.get(frame["verify_read"])
                if prior is None:
                    return {**result, "reusable": False}
                # Host validation normalizes absent headers to an empty mapping.
                # Bind all GET inputs to the original, canonical request instance.
                previous_source, previous, identity = prior
                if (
                    (previous_source, identity) != (source, expected)
                    or previous.method != "GET" or previous.body is not None or previous.headers
                    or (previous.source_id, previous.path, previous.query) != (source_id, path, query)
                ):
                    return rejected
                pending = check(previous, expected=expected)
            else:
                pending = fetch(request, expected=expected)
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
        if "verify_read" in frame:
            if type(response) is not bool:
                return rejected
            return {**result, "reusable": response}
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
        if "remember" in frame:
            # Only an opaque handle leaves this port. Core checks the original
            # request instance, caller, grant revision and issuer expiry on reuse.
            result["receipt"] = None
            if (
                callable(getattr(self.http, "can_reuse_player_read", None))
                and not any(k.lower() == "cache-control" for k in response.headers)
            ):
                receipt = secrets.token_hex(16)
                self._reads[receipt] = source, request, expected
                if len(self._reads) > 16:
                    del self._reads[next(iter(self._reads))]
                result["receipt"] = receipt
        return {**result, "body": base64.b64encode(response.body).decode("ascii")}
