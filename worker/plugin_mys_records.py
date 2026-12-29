"""Revalidate stored account rows and enrolled devices around host-authorized reads."""

import asyncio
from dataclasses import dataclass, field
import hashlib
import json

from port_errors import MissingPort


@dataclass(frozen=True)
class _RandomSelection:
    first_id: int
    row_id: int
    cookie: str = field(repr=False)


@dataclass(frozen=True)
class _StoredSession:
    row_id: int
    field: str
    mode: str
    selection: _RandomSelection | None = None
    main_uid: str | None = None

    async def current_row(self, users, account, game):
        if self.main_uid is not None:
            from plugin_account_cookie import mapped_role_row

            return await mapped_role_row(users, account.uid, game, self)
        from plugin_mys import _owner_models

        models = _owner_models()
        if models is None or models.GsUser is not users:
            return None
        # An initially direct role can become an alias between commands or
        # while the host is checking a receipt. The old row can still exist.
        target = account.uid
        if await models.GsUID.get_main_uid(target, game) != target:
            return None
        row = await self.select_row(users, target, game)
        if await models.GsUID.get_main_uid(target, game) != target:
            return None
        return row

    async def select_row(self, users, uid, game):
        if self.selection is None:
            return await users.select_data_by_uid(uid, game)
        from plugin_account_cookie import replacement_row

        return await replacement_row(
            users, uid, game, self.selection.first_id, self.selection.cookie,
            self.selection.row_id, return_first=self.row_id == self.selection.first_id,
        )


class _StoredRecordMethods:
    """Private MysApi calls. Resolve the owning API's active grant at call time."""

    async def _read_card_for_device(self, url, query, credential, game, overseas):
        """Compare the selected game device without forwarding any caller headers."""
        import re

        from player_http import MissingPlayerAuthority, read_account, read_target
        from plugin_mys import _owner_models, _read_player_get

        models = _owner_models()
        uid = query["uid"]
        if models is None or game not in (None, "gs", "sr") or not credential:
            raise MissingPlayerAuthority()
        read_target(url, query, uid, credential)

        async def selected():
            if _owner_models() is not models or await self.get_uid(uid, game) != uid:
                raise MissingPlayerAuthority()
            row = await models.GsUser.select_data_by_uid(uid, game)
            if (
                row is None or row.mys_id != uid or row.cookie != credential
                or type(row.device_id) is not str
                or not re.fullmatch(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", row.device_id)
                or type(row.fp) is not str or not re.fullmatch(r"[0-9a-f]{13}", row.fp)
                or (self.is_legacy_shared_fp(row.fp) and not row.device_info)
            ):
                raise MissingPlayerAuthority()
            return row.id, row.device_id, row.fp, row.device_info

        original = await selected()
        _, device, fp, info = original
        application = dict(self._HEADER_OS if overseas else self._HEADER)
        application["x-rpc-device_id"] = device
        application["x-rpc-device_fp"] = fp
        if info is not None:
            application["User-Agent"] = self._device_user_agent(info, application.get("User-Agent"))
        comparison = ["ds", sorted((k.lower(), v) for k, v in application.items())]
        digest = hashlib.sha256(json.dumps(comparison, separators=(",", ":")).encode("ascii")).hexdigest()

        async def current():
            return await selected() == original

        async def read(retrying):
            if retrying and not await current():
                raise MissingPlayerAuthority()
            raw = await read_account(
                url, query, uid, credential, application_sha256=digest, guard=current,
            )
            if not await current():
                raise MissingPlayerAuthority()
            return raw

        return await _read_player_get(read)

    async def _read_stored_session(self, url, header, game, proof, params, *, selection=None):
        """Session requests still require one exact, enrolled owner role."""
        from player_http import MissingPlayerAuthority, read_account
        from player_sources import resolve_route, role_arguments, WEB_SESSION_ARGUMENTS
        from plugin_mys import ROLE_MODULES, _WebProofIntent, _owner_models, _read_player_get

        models = _owner_models()
        route = resolve_route(ROLE_MODULES.get(game), url)
        application = dict(header)
        credential = application.pop("Cookie", None)
        if (
            models is None or not proof.current() or not route or route[1][3] != "session"
            or application.pop("DS", None) is not proof
            or type(credential) is not str or not credential
            or not all(type(k) is str and type(v) is str for k, v in application.items())
            or len({k.lower() for k in application}) != len(application)
        ):
            raise MissingPlayerAuthority()
        web = route[0] in WEB_SESSION_ARGUMENTS
        params = {} if params is None else params
        if web != (type(proof) is _WebProofIntent):
            raise MissingPlayerAuthority()
        try:
            role_arguments(route[0], params)
        except ValueError:
            raise MissingPlayerAuthority() from None
        users = models.GsUser
        column = users.get_gameid_name(game)
        territory = "region" if game == "gs" else game + "_region"

        async def selected():
            rows = await users.select_rows(stoken=credential)
            if not rows or len(rows) != 1:
                raise MissingPlayerAuthority()
            row = rows[0]
            if selection is not None:
                stored, account = selection
                # The widget has no role parameter. Authorize the session
                # holder and revalidate the typed caller's role selection.
                holder = stored.main_uid or account.uid
                if row.id != stored.row_id or getattr(row, column) != holder:
                    raise MissingPlayerAuthority()
                current = await stored.current_row(users, account, game)
                if (
                    current is None or current.id != row.id or current.mys_id != row.mys_id
                    or current.stoken != credential or getattr(current, column) != holder
                    or getattr(current, territory) != getattr(row, territory)
                    or getattr(row, territory) != self.get_server_id(holder, game)
                ):
                    raise MissingPlayerAuthority()
            return (row.id, row.mys_id, getattr(row, column), getattr(row, territory),
                    row.device_id, row.fp, row.device_info)

        original = await selected()
        _, account_id, role, region, device_id, fp, _ = original
        if not proof.current():
            raise MissingPlayerAuthority()
        if not web and (not device_id or not fp or application.get("x-rpc-device_id") != device_id
                        or application.get("x-rpc-device_fp") != fp):
            raise MissingPlayerAuthority()
        encoded = json.dumps(
            ["ds", sorted((k.lower(), v) for k, v in application.items())],
            ensure_ascii=True, separators=(",", ":"),
        ).encode("ascii")
        # Role and region are verified against the grant, never added to the URL.
        query = {"role_id": role, "server": region, **params}
        digest = hashlib.sha256(encoded).hexdigest()

        async def current():
            return await selected() == original and proof.current()

        async def read_session(retrying):
            if retrying and not await current():
                raise MissingPlayerAuthority()
            raw = await read_account(
                url, query, account_id, credential, application_sha256=digest, guard=current,
            )
            if not await current():
                raise MissingPlayerAuthority()
            return raw

        return await _read_player_get(read_session)

    async def _stored_device(self, stored, account, game, credential, *, initialize):
        from plugin_mys import _owner_models

        models = _owner_models()
        if models is None:
            return None
        row = await stored.current_row(models.GsUser, account, game)
        expected = {
            "id": stored.row_id,
            stored.field: credential,
            "fp": account.fp,
            "device_info": account.device_info,
        }
        if row is None or any(getattr(row, k) != v for k, v in expected.items()):
            return None
        if stored.mode == "RANDOM":
            if row.status:
                return None
            expected["status"] = row.status
        if row.fp is None:
            raise MissingPort("account device fingerprint issuer unavailable")
        if row.device_id is not None:
            return row.device_id
        if not initialize:
            return None
        from plugin_account_devices import initialize_device

        return await initialize_device(
            models.GsUser, account.uid, game, self.get_device_id(), expected=expected
        )

    def _device_user_agent(self, device_info, current=""):
        if isinstance(current, str) and current.startswith(("okhttp/", "HYPContainer/")):
            return current
        _, model, version, build = self._parse_device_info(device_info)
        return (
            f"Mozilla/5.0 (Linux; Android {version}; {model} Build/{build}; wv) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 "
            f"Chrome/126.0.6478.133 Mobile Safari/537.36 miHoYoBBS/{self.mysVersion}"
        )

    async def _read_stored_role(self, account, game, url, params, header, stored, authorized, *, unsigned=False):
        from player_http import read_account
        from plugin_mys import (
            ROLE_MODULES, _IssuerProofIntent, _RequestIdentifier, _WebProofIntent,
            _decode_response, _owner_models, _read_player_get, _require_root_operation,
        )
        from player_sources import (
            ACTIVITY_READS, FIXED_GETS, LEDGER_ROUTES, ORDERED_GETS, OVERSEAS_ENROLLED_RECORDS, REQUEST_ID_READS,
            ROLE_JSON, resolve_route, role_parameters,
        )
        from port_errors import Unsupported

        is_os = self.check_os(account.uid, game)
        module = ROLE_MODULES.get(game)
        territory = "os" if is_os else "cn"
        route = resolve_route(module, url, unsigned=unsigned)
        if route is None or route[1][3] != "role" or route[1][2] not in (territory, "both"):
            raise MissingPort("account request authorization unavailable")
        enrolled_record = route[0] in OVERSEAS_ENROLLED_RECORDS.get(module, {})
        region = self.get_server_id(account.uid, game)
        uid_key, region_key = role_parameters(route[0])
        if params.get(uid_key) != account.uid or params.get(region_key) != region:
            return -51
        users = _owner_models().GsUser
        uid_field, region_field = ("uid", "region") if game == "gs" else ("sr_uid", "sr_region")
        credential_uid = stored.main_uid or account.uid
        credential_region = self.get_server_id(credential_uid, game)

        def matches(row):
            return (
                row is not None and row.id == stored.row_id and row.cookie == account.cookie
                and getattr(row, uid_field) == credential_uid
                and getattr(row, region_field) == credential_region
                and (stored.mode != "RANDOM" or not row.status)
            )

        row = await stored.current_row(users, account, game)
        if not matches(row) or not row.mys_id:
            return -51
        application_sha256 = None
        application = None
        request_id = REQUEST_ID_READS.get(route[0])
        activity = ACTIVITY_READS.get(route[0])
        fixed = FIXED_GETS.get(route[0])
        ordered = ORDERED_GETS.get(route[0])
        bundle = account.cookie
        if activity:
            if type(header) is not dict or header.get("Cookie") != row.cookie:
                raise Unsupported("activity cookie differs from selected role")
            if is_os:
                proof = header.get("DS")
                if type(proof) is not _IssuerProofIntent or proof.query is not None or not proof.current():
                    raise Unsupported("activity proof must belong to the current owner")
            elif header != {
                "Cookie": row.cookie, "x-rpc-signgame": activity.application,
                "Origin": "https://act.mihoyo.com", "Referer": "https://act.mihoyo.com/",
                "X-Requested-With": "com.mihoyo.hyperion", "User-Agent": self._HEADER["User-Agent"],
            }:
                raise Unsupported("invalid activity application")
        if ordered:
            from plugin_role_cookie import ordered_application

            bundle, application = ordered_application(ordered, params, header, row.cookie, self._HEADER)
        elif (module, route[0]) in LEDGER_ROUTES:
            application = dict(header or {})
            proof = application.pop("DS", None)
            expected = _IssuerProofIntent if is_os else _WebProofIntent
            if (
                type(proof) is not expected or proof.query is not None or not proof.current()
                or application.pop("Cookie", None) != row.cookie
                or any(type(k) is not str or k.lower() in ("cookie", "ds") for k in application)
            ):
                raise Unsupported("ledger proof differs from the enrolled role")
            if request_id:
                if type(application.pop(request_id, None)) is not _RequestIdentifier:
                    raise Unsupported("expected a host-issued request identifier")
            elif row.device_info is not None and stored.main_uid is None:
                application["User-Agent"] = self._device_user_agent(row.device_info, application.get("User-Agent"))
        elif activity and not activity.requires_device:
            application = {key: value for key, value in header.items() if key != "Cookie"}
        elif not is_os or fixed:
            # Native endpoint_request merges the caller's application profile
            # into the defaults, then fills device metadata from the role row.
            # The host supplies the credential and proof for the verified read.
            defaults = self._HEADER_OS if is_os and not unsigned else self._HEADER
            application = dict(header) if activity else {**defaults, **(header or {})}
            if "Cookie" in application and application.pop("Cookie") != row.cookie:
                raise Unsupported("role cookie differs from the selected session")
            if "DS" in application:
                proof = application.pop("DS")
                if (type(proof) is not _IssuerProofIntent or not proof.current()
                        or proof.query != "&".join(f"{k}={v}" for k, v in params.items())):
                    raise Unsupported("role arguments differ from the requested proof")
            if any(
                type(key) is not str or key.lower() in ("ds", "cookie")
                for key in application
            ):
                raise Unsupported("unsupported domestic application profile")
            if "x-rpc-device_id" not in application or "x-rpc-device_fp" not in application:
                if row.fp is None:
                    from player_http import read_target
                    from plugin_account_intake import initialize_user_fingerprint

                    # Like the native low-level request, initialize only when
                    # filling device headers. Validate the read before consuming
                    # a separate, profile-bound issuer grant.
                    read_target(url, params, row.mys_id, account.cookie, unsigned=unsigned)
                    _require_root_operation()
                    if stored.selection is not None or not authorized():
                        raise Unsupported("device initialization requires the selected owner")
                    async with asyncio.timeout(5):
                        fingerprint = await initialize_user_fingerprint(
                            users, row, credential_uid, game
                        )
                    current = await stored.current_row(users, account, game)
                    if (
                        not authorized() or not matches(current)
                        or current.fp != fingerprint
                        or any(getattr(current, key) != getattr(row, key)
                               for key in ("mys_id", "stoken", "device_id", "device_info"))
                    ):
                        raise Unsupported("role or device changed during initialization")
                    row = current
                application["x-rpc-device_id"] = row.device_id
                application["x-rpc-device_fp"] = row.fp
            if row.device_info is not None:
                application["User-Agent"] = self._device_user_agent(row.device_info, application.get("User-Agent"))
        elif header:
            proof = header.get("DS")
            if (type(proof) is not _IssuerProofIntent
                    or not proof.current() or header.get("Cookie") != row.cookie):
                raise Unsupported("the player source cannot deliver caller-supplied headers")
            application = {
                name: value for name, value in header.items() if name not in ("DS", "Cookie")
            }
            if proof.query is not None:
                if proof.query != "&".join(f"{key}={value}" for key, value in params.items()):
                    raise Unsupported("role arguments differ from the requested proof")
            if proof.query is not None or "role_id" in params:
                application.setdefault("x-rpc-device_id", row.device_id)
                application.setdefault("x-rpc-device_fp", row.fp)
        if application is not None:
            if not ordered and not request_id and (not activity or activity.requires_device) and (
                not row.device_id or not row.fp or application.get("x-rpc-device_id") != row.device_id
                or application.get("x-rpc-device_fp") != row.fp
            ):
                raise Unsupported("the player source requires the enrolled device")
            if (not all(type(k) is str and type(v) is str for k, v in application.items())
                    or len({key.lower() for key in application}) != len(application)):
                raise Unsupported("invalid application headers")
            # Only compare the request with the host's independently authorized
            # header profile. No caller-supplied headers go onto the wire.
            comparison = ["ds", sorted((k.lower(), v) for k, v in application.items())]
            if ordered:
                comparison.append(ordered.projection())
            if activity and not (activity.forward_role and activity.forward_proof):
                comparison.append(["role-get-v1", activity.forward_role, activity.forward_proof])
            if fixed:
                if not fixed.forward_proof:
                    comparison.append(["role-get-v1", True, False])
                comparison.append(["fixed-role-get-v1", fixed.flags])
            if request_id:
                comparison.append(["request-id-v1", request_id.lower()])
            encoded = json.dumps(comparison, ensure_ascii=True, separators=(",", ":")).encode("ascii")
            application_sha256 = hashlib.sha256(encoded).hexdigest()
        if enrolled_record and (
            row.device_info or row.device_id != self.get_overseas_device_id(row.mys_id)
            or row.fp != self.get_overseas_device_fp(row.mys_id)
        ):
            raise Unsupported("role record requires the enrolled overseas device profile")
        context = {} if application_sha256 is None else {"application_sha256": application_sha256}
        if fixed:
            context["unsigned"] = unsigned
        query = dict(params)

        async def same_row():
            after = await stored.current_row(users, account, game)
            if not matches(after) or after.mys_id != row.mys_id:
                if stored.main_uid is not None:
                    raise Unsupported("role mapping or account changed during read")
                return False
            return not (enrolled_record or application_sha256 is not None) or (
                after.device_info == row.device_info and after.device_id == row.device_id and after.fp == row.fp
            )

        async def current():
            return await same_row() and authorized()

        async def read_role(retrying):
            if retrying and not await current():
                return None
            # The nested account lease ends after this method returns. A cache
            # hit must re-read the selected row under the caller's live lease.
            raw = await read_account(url, query, row.mys_id, bundle, guard=same_row, **context)
            return raw if await current() else None

        # JSON operations can use POST, even on a read-only player source.
        if route[0] in ROLE_JSON:
            raw = await read_role(False)
            return -51 if raw is None else _decode_response(raw, complete_json=True)
        return await _read_player_get(read_role)
