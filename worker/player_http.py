"""Private, task-scoped channel for the fixed player credential GET operations."""

import asyncio
import base64
import binascii
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import json
import re
import sys

from player_sources import (
    MAX_BODY, ROLE_JSON, matches, player_policies, resolve_route, resource_policy,
    role_arguments, role_body,
)
from port_errors import Unsupported


class MissingPlayerAuthority(Unsupported):
    def __init__(self):
        super().__init__("player read requires current verified host authority")


class PlayerReadFailed(RuntimeError):
    """The bound source failed to deliver a complete authorized response."""


class PlayerExchangeUnknown(PlayerReadFailed):
    """The issuer may have consumed this input without confirming the result."""


@dataclass(repr=False)
class Lease:
    module: str
    nonce: str
    write: object
    actor: str
    adapter: str
    policies: tuple = field(default=(), kw_only=True)
    task: object = field(default_factory=asyncio.current_task)
    sequence: int = 0
    io_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def __post_init__(self):
        self.policies = player_policies(self.module, self.policies)


_current = ContextVar("player_http_lease", default=None)


def has_player_lease():
    lease = _current.get()
    if lease is None or lease.task is None:
        return False
    try:
        return lease.task is asyncio.current_task()
    except (
        RuntimeError
    ):  # A thread may inherit context variables but has no event loop.
        return False


def has_role_read_lease():
    """A directly awaited record task may also read a fixed role resource."""
    try:
        session_owner(_current.get())
    except (MissingPlayerAuthority, RuntimeError):
        return False
    return True


@contextmanager
def player_scope(module, nonce, write, actor, adapter, *, policies=()):
    if type(nonce) is not str or not re.fullmatch("[0-9a-f]{32}", nonce):
        raise MissingPlayerAuthority()
    lease = Lease(module, nonce, write, actor, adapter, policies=policies)
    token = _current.set(lease)
    try:
        yield lease.io_lock
    finally:
        lease.task = None
        _current.reset(token)


def read_target(url, query, account_id, cookie, *, unsigned=False):
    """Validate the exact source and arguments before any dependent issuer operation."""
    from player_sources import role_parameters

    lease = _current.get()
    if (
        not has_role_read_lease()
        or type(cookie) is not str
        or not cookie
        or type(query) is not dict
        or type(url) is not str
    ):
        raise MissingPlayerAuthority()
    candidates = {
        route for policy in lease.policies
        if (route := resolve_route(policy, url, unsigned=unsigned)) is not None
    }
    if len(candidates) != 1:
        raise MissingPlayerAuthority()
    source, (_, _, _, kind) = candidates.pop()
    module = resource_policy(lease.policies, source)
    if not has_player_lease() and (kind != "role" or source in ROLE_JSON):
        raise MissingPlayerAuthority()
    fields = {}
    if kind == "account":
        if query != {"uid": account_id}:
            raise MissingPlayerAuthority()
        role = region = None
    else:
        uid_key, region_key = role_parameters(source)
        if not {uid_key, region_key} <= set(query):
            raise MissingPlayerAuthority()
        role, region = query[uid_key], query[region_key]
        extra = {k: v for k, v in query.items() if k not in (uid_key, region_key)}
        try:
            if source in ROLE_JSON:
                fields["role_json"] = role_body(source, extra)
            elif role_arguments(source, extra):
                fields["arguments"] = extra
        except ValueError:
            raise MissingPlayerAuthority() from None
    if not matches(module, source, account_id, role, region):
        raise MissingPlayerAuthority()
    return lease, source, role, region, fields


async def read_account(url, query, account_id, cookie, *, application_sha256=None, unsigned=False):
    from player_sources import APPLICATION_READS, REQUIRED_APPLICATION_READS

    lease, source, role, region, fields = read_target(url, query, account_id, cookie, unsigned=unsigned)
    module = resource_policy(lease.policies, source)
    if (module, source) in REQUIRED_APPLICATION_READS and application_sha256 is None:
        raise MissingPlayerAuthority()
    if application_sha256 is not None:
        if (
            (module, source) not in APPLICATION_READS
            or type(application_sha256) is not str
            or not re.fullmatch("[0-9a-f]{64}", application_sha256)
        ):
            raise MissingPlayerAuthority()
        fields["application_sha256"] = application_sha256
    return await _exchange(
        lease,
        source,
        {
            "player_get": source,
            "account_id": account_id,
            "role_id": role,
            "region": region,
            "credential_sha256": hashlib.sha256(cookie.encode("utf8")).hexdigest(),
            **fields,
        },
    )


async def read_form(module, source, choice, digest, deadline_ns):
    from plugin_account_intake import require_account_owner
    from player_sources import FORM_CHOICES, FORM_SOURCE, FORM_MODULE

    lease = _current.get()
    if (
        not has_player_lease()
        or lease.module != module
        or module != FORM_MODULE
        or source != FORM_SOURCE
        or choice not in FORM_CHOICES
        or not re.fullmatch(r"[0-9a-f]{64}", digest)
    ):
        raise MissingPlayerAuthority()
    require_account_owner(lease.adapter, lease.actor)
    return await _exchange(
        lease,
        source,
        {
            "deadline_ns": deadline_ns,
            "player_form": source,
            "choice": choice,
            "credential_sha256": digest,
        },
    )


async def exchange_player_reference(kind, account_id, value, *, territory="os", account_tokens=False, game_session=False, role_cookie=False, role_session=None, standalone=False):
    from plugin_account_intake import require_account_owner
    from player_sources import (
        SOURCES, ROLE_COOKIES, REFERENCE_KINDS, DEVICE_OPERATIONS, GAME_SESSION,
        ACCOUNT_PROJECTIONS, ROLE_SESSIONS, ROLE_PROFILE, ROLE_DEVICE, digits,
    )

    lease = _current.get()
    if (
        not has_player_lease()
        or not lease.policies
        or type(kind) is not str
        or (territory != "cn" if kind in DEVICE_OPERATIONS else kind not in REFERENCE_KINDS)
        or type(territory) is not str
        or territory not in SOURCES
        or (standalone and (
            kind != "device_initialize" or account_tokens or game_session or role_cookie or role_session is not None
        ))
        or (account_tokens and (game_session or (territory, kind) not in ACCOUNT_PROJECTIONS))
        or (role_session is not None and (
            "sayugs" not in lease.policies or kind != "session" or not digits(role_session)
            or account_tokens or role_cookie or game_session
        ))
        or (role_cookie and ("sayugs" not in lease.policies or kind != "cookie" or account_tokens or game_session))
        or (game_session and (territory, kind) != ("cn", "session"))
        or not digits(account_id)
        or type(value) is not str
        or not 0 < len(value) <= 4096
    ):
        raise MissingPlayerAuthority()
    require_account_owner(lease.adapter, lease.actor)
    sources = ROLE_SESSIONS if role_session is not None else ROLE_COOKIES if role_cookie else SOURCES
    source = ROLE_DEVICE if standalone else sources[territory]
    reference = await _exchange(
        lease,
        source,
        {
            "player_reference": source,
            "kind": kind,
            "account_id": account_id,
            "credential_sha256": hashlib.sha256(value.encode("utf8")).hexdigest(),
            **({"projection": ACCOUNT_PROJECTIONS[territory, kind]} if account_tokens else {}),
            **({"projection": GAME_SESSION} if game_session else {}),
            **({"projection": ROLE_PROFILE, "role_id": role_session} if role_session is not None else {}),
        },
    )
    require_account_owner(lease.adapter, lease.actor)
    return reference


def session_owner(lease):
    import plugin_bindings
    from plugin_record_tasks import record_owner

    owner = plugin_bindings._current.get()
    task = asyncio.current_task()
    if (
        lease is None
        or lease.task is None
        or owner is None
        or not owner.active
        or not owner.account_records
        or lease.task is not owner.task
        or (lease.actor, lease.adapter) != (owner.actor, owner.adapter)
        or task is None
        or task.cancelling()
    ):
        raise MissingPlayerAuthority()
    if task is not lease.task:
        import plugin_orm

        if record_owner(plugin_orm._runtime, owner, task) is None:
            raise MissingPlayerAuthority()


async def request_role_session(role, region, digest, deadline_ns):
    from player_sources import role_session_target

    if not role_session_target(role, region):
        raise MissingPlayerAuthority()
    return await _owner_form("role_session", role, region, digest, deadline_ns, {})


async def request_owner_form(resource, role, region, digest, deadline_ns):
    from player_sources import OWNER_FORMS, role_session_target

    spec = OWNER_FORMS.get(resource)
    if spec is None or (spec.role_scoped and not role_session_target(role, region)):
        raise MissingPlayerAuthority()
    if not spec.role_scoped and (role is not None or region is not None):
        raise MissingPlayerAuthority()
    return await _owner_form(
        "owner_form", role, region, digest, deadline_ns, {"resource": resource}
    )


async def _owner_form(operation, role, region, digest, deadline_ns, fields):
    from player_sources import FORM_MODULE, FORM_SOURCE

    lease = _current.get()
    session_owner(lease)
    if lease.module != FORM_MODULE or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise MissingPlayerAuthority()
    result = await _exchange(
        lease,
        FORM_SOURCE,
        {
            operation: FORM_SOURCE,
            **fields,
            "role_id": role,
            "region": region,
            "credential_sha256": digest,
            "deadline_ns": deadline_ns,
        },
    )
    session_owner(lease)
    return result


async def _exchange(lease, source, frame):
    from player_sources import ROUTES

    spec = ROUTES.get((resource_policy(lease.policies, source), source))
    role_get = (
        frame.get("player_get") == source and spec is not None
        and spec[3] == "role" and source not in ROLE_JSON
    )
    async with lease.io_lock:
        if role_get or "role_session" in frame or "owner_form" in frame:
            session_owner(lease)
        elif not has_player_lease():
            raise MissingPlayerAuthority()
        result = await _locked_exchange(lease, source, frame)
        if role_get:
            # The parent may have resumed after another branch failed, or
            # the generation may have retired while we drained the reply.
            session_owner(lease)
        return result


def _receipt_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("ambiguous exchange receipt")
    return result


async def _locked_exchange(lease, source, frame):
    form = bool(frame.keys() & {"player_form", "role_session", "owner_form"})
    exchange = "player_reference" in frame
    unconfirmed = PlayerExchangeUnknown if exchange else PlayerReadFailed
    lease.sequence += 1
    try:
        lease.write({**frame, "invocation": lease.nonce, "seq": lease.sequence})
    except OSError:
        lease.task = None
        raise unconfirmed() from None
    # On host cancellation the exchange closes this process. If only the local
    # callback is cancelled, consume its pending frame before stdin is reused.
    limit = ((MAX_BODY + 2) // 3) * 4 + 512
    receiving = asyncio.create_task(asyncio.to_thread(sys.stdin.buffer.readline, limit))
    try:
        raw = await asyncio.shield(receiving)
    except asyncio.CancelledError:
        lease.task = None
        await asyncio.shield(receiving)
        raise
    except OSError:
        raise unconfirmed() from None
    try:
        reply = json.loads(raw, object_pairs_hook=_receipt_object if exchange else None)
        if (
            not raw.endswith(b"\n")
            or type(reply) is not dict
            or reply["invocation"] != lease.nonce
            or reply["source"] != source
            or type(reply["seq"]) is not int
            or reply["seq"] != lease.sequence
        ):
            raise unconfirmed()
        if set(reply) == {"source", "invocation", "seq", "error"}:
            if form and reply["error"] == "timeout":
                raise asyncio.TimeoutError
            if reply["error"] == "player_read_unavailable":
                raise MissingPlayerAuthority()
            raise unconfirmed()
        if exchange:
            from player_sources import (
                DEVICE_OPERATIONS, valid_device_result,
                valid_account_tokens, valid_exchange_result,
            )

            if frame["kind"] in DEVICE_OPERATIONS:
                if set(reply) != {"source", "invocation", "seq", "code", "metadata"} or not valid_device_result(
                    reply["code"], reply["metadata"]
                ):
                    raise PlayerExchangeUnknown()
                return reply["code"], tuple(reply["metadata"])
            if "projection" in frame:
                if set(reply) != {"source", "invocation", "seq", "code", "fields"}:
                    raise PlayerExchangeUnknown()
                code, fields = reply["code"], reply["fields"]
                if type(code) is int and code == 0:
                    from player_sources import GAME_SESSION, ROLE_PROFILE, valid_game_session, valid_role_session

                    if frame["projection"] == ROLE_PROFILE:
                        if valid_role_session(fields):
                            return fields
                    elif frame["projection"] == GAME_SESSION:
                        if valid_game_session(fields, frame["account_id"]):
                            return fields
                    elif valid_account_tokens(fields, source, frame["kind"], frame["projection"]):
                        return fields
                if fields is None and valid_exchange_result(frame["kind"], code, None):
                    return code
                raise PlayerExchangeUnknown()
            if set(reply) != {
                "source",
                "invocation",
                "seq",
                "code",
                "reference",
            } or not valid_exchange_result(frame["kind"], reply["code"], reply["reference"]):
                raise PlayerExchangeUnknown()
            return reply["code"] if reply["code"] else reply["reference"]
        keys = {"source", "invocation", "seq", "body"}
        if form:
            mime = reply.get("mime")
            if type(mime) is not str or not mime.isascii() or not 0 < len(mime) <= 128:
                raise PlayerReadFailed()
            keys.add("mime")
        if set(reply) != keys:
            raise PlayerReadFailed()
        body = base64.b64decode(reply["body"], validate=True)
    except MissingPlayerAuthority:
        raise
    except (ValueError, TypeError, KeyError, RecursionError, binascii.Error):
        raise unconfirmed() from None
    if len(body) > MAX_BODY:
        raise PlayerReadFailed()
    return (body, mime) if form else body
