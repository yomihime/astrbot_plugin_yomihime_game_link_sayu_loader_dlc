"""Independent approved templates for the domestic pre-Cookie test issuer."""

from contextlib import asynccontextmanager
from hashlib import md5, sha256
from uuid import NAMESPACE_URL, uuid3
import json

from contracts.mys.fixture_role_ids import NOTE_DEVICE
from contracts.mys.mys_package_session_fixture import ACCOUNT
from contracts.mys.mys_role_card_contract import application_constants


def template(values):
    return sha256(json.dumps(values, separators=(",", ":")).encode("ascii")).hexdigest()


def account_device(account):
    # Calculated from the synthetic publisher ID, independent of the role seed.
    device = str(uuid3(NAMESPACE_URL, str(account)))
    return device, md5(device.encode(), usedforsecurity=False).hexdigest()[:13]


def account_cookie_application(account):
    device, fingerprint = account_device(account)
    static = sorted((k.lower(), v) for k, v in application_constants(False).items())
    return template([
        "session-cookie-cn-account-v1", "GET",
        "https://passport-api.mihoyo.com/account/auth/api/getCookieAccountInfoBySToken",
        static, device, fingerprint, "stoken-uid",
    ])


class CookieDevice:
    source = "sayu_role_device"

    def __init__(self, fingerprint):
        self.fp = fingerprint
        self.events = []
        self.approved = template([
            "role-fingerprint-v1", "gs", "POST",
            "https://public-data-api.mihoyo.com/device-fp/api/getFp",
            sorted((k.lower(), v) for k, v in application_constants(False).items()),
            "native-default", "fresh-device-and-seed",
        ])

    @asynccontextmanager
    async def servers(self, case, policy, root, **options):
        from tests.fixtures.player_delivery import player_peer
        from tests.fixtures.player_exchange import LiveIssuer
        from ygl_test_subject.services.player_delivery import PlayerDelivery
        from ygl_test_subject.services.player_source import PlayerReadPolicy, PlayerRoleQuery

        def issue(kind, selector, claims):
            assert kind == "device_initialize" and selector == self.approved
            assert claims["role_id"] == claims["sub"] == ACCOUNT
            assert claims["region"] == "os_euro"
            self.events.append("device")
            return 0, {
                "device_id": NOTE_DEVICE, "fingerprint": self.fp,
                "seed_id": "sample-seed", "seed_time": "1700000000000",
            }, claims["exchange_inputs"], claims["credential_sha256"]

        init = PlayerReadPolicy(
            policy.module_id, self.source, "public-data-api.mihoyo.com", "/device-fp/api/getFp",
            "account", PlayerRoleQuery("uid", "region", ("os_euro",)),
            PlayerDelivery(None, exchange_path="/exchange", role_exchange="device_initialize"),
        )
        issuer = LiveIssuer(root / "preparation.sqlite", issue)
        routes = {}
        async with player_peer(policy, local_routes=routes, **options) as primary, player_peer(
            init, configure_app=issuer.configure, local_routes=routes, issuer_host="prepare.example.test",
        ) as self.peer:
            case.approved_peers = (primary, self.peer)
            yield primary

    def confirm(self, sid):
        code = self.peer.confirm(sid, ACCOUNT, b"preparation", role=ACCOUNT, region="os_euro")
        self.peer.codes[code][1].update(
            exchange_inputs={"cookie": [], "session": []}, device_input_sha256=self.approved,
        )
        return code

    def observe_cookie(self, claims, *, selector=None, enroll=False):
        if selector is None:
            assert claims["cookie_application_sha256"] == account_cookie_application(ACCOUNT)
        else:
            assert claims["cookie_applications"][selector] == {
                "sha256": account_cookie_application(ACCOUNT), "device_enrollment": enroll,
            }
        assert self.events[-1] == "device"
        self.events.append("cookie")

    async def authorize(self, login, command, *, renew=False):
        if renew:
            assert (await command("fixture-revoke " + self.source)).status.value == "success"
        await login(self.source)
