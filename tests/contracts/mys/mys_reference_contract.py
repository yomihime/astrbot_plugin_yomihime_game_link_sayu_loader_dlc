"""Check issuer-private references with both unmodified game packages on loopback."""

import argparse
import asyncio
from contextlib import closing
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import uuid

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.mys.mys_package_session_fixture import ACCOUNT, UID, account_response
from contracts.mys.mys_role_card_contract import application_constants
from contracts.delivery.player_delivery_contract import add_core_archive_options, check, private_text
from contracts.mys.mys_reference_oracle import NativeExchange, fingerprint


def sha(value):
    return hashlib.sha256(value.encode("utf8")).hexdigest()


def private_frame_image(result):
    """Read the single image directly from a private command reply."""
    assert result.status.value == "success" and result.privacy.value == "private"
    assert result.document is None
    ((part,),) = result.command_reply.frames
    assert part.kind == "image" and type(part.data) is bytes and part.data
    return part.data


def registered_fixture_device(account, rejected=False):
    """Existing loopback issuer's sole pre-enrolled synthetic identity."""
    assert account == ACCOUNT
    device = str(uuid.uuid3(uuid.NAMESPACE_URL, account))
    fp = hashlib.md5(device.encode("ascii"), usedforsecurity=False).hexdigest()[:13]
    return {"id": device, "fp": "0" * 13 if rejected else fp}


class Scenario:
    worker_script = __file__

    def __init__(self, args, root):
        self.game = args.profile
        self.input_kind = args.kind
        self.expect_exchange_denied = getattr(args, "expect_exchange_denied", False)
        self.profile = root / "profile"
        self.prefix, self.region, self.path = (
            ("gs", "os_usa", "/game_record/genshin/api/dailyNote") if self.game == "genshin"
            else ("sr", "prod_official_usa", "/game_record/hkrpg/api/note")
        )
        self.card = "/game_record/card/wapi/getGameRecordCard"
        self.ticket, self.session_input = secrets.token_hex(20), secrets.token_hex(20)
        self.session = "ygls1_" + secrets.token_hex(32)
        self.cookie = "yglc1_" + secrets.token_hex(32)
        self.stored_session = self.session if args.kind == "ticket" else self.session_input
        self.cookies = {"account_id": ACCOUNT}
        if args.kind == "session":
            self.cookies["stoken"] = self.session_input
        self.cookies.update(stuid=ACCOUNT, stoken=self.stored_session, cookie_token=self.cookie)
        self.serialized = ";".join(f"{k}={v}" for k, v in self.cookies.items())
        self.rejected_device = False
        self.native_exchange = NativeExchange(args.reference_source, self)
        (self.original,) = [
            c for c in json.loads(args.native.read_bytes())["cases"] if c["case"] == "status"
        ]

    def player_policy(self, owner):
        from ygl_test_subject.services.player_delivery import PlayerDelivery, PlayerApplicationHeaders
        from ygl_test_subject.services.player_source import PlayerReadPolicy, PlayerRoleQuery

        static = application_constants(True)
        if self.game == "starrail":
            static.update({"x-rpc-device_model": "Mi 10", "x-rpc-sys_version": "13"})
        return PlayerReadPolicy(
            owner, "sayu_player_os", "bbs-api-os.hoyolab.com", self.path, "account",
            PlayerRoleQuery("role_id", "server", (self.region,)),
            PlayerDelivery(
                self.card, cookie_names=tuple(self.cookies), proof_header="DS",
                role_headers=PlayerApplicationHeaders(tuple(static.items()), issuer_device=True),
                issuer_references=True,
            ),
        )

    def external_peer(self, policy):
        from tests.fixtures.player_delivery import player_peer

        def authorize(target):
            assert target["account"] == ACCOUNT and target["credential_sha256"] == sha(self.serialized)
            return self.cookies.copy(), secrets.token_urlsafe(32)

        def data(path, query):
            expected = {"uid": ACCOUNT} if path == self.card else {"role_id": UID, "server": self.region}
            assert path in (self.card, self.path) and query == expected
            return account_response(path, self.game)

        return player_peer(policy, reply=data, material=authorize, configure_app=self.native_exchange.configure)

    def confirm(self, peer, session):
        self.peer = peer
        peer.device_for_account = lambda account: registered_fixture_device(account, self.rejected_device)
        code = peer.confirm(session, ACCOUNT, self.serialized.encode(), role=UID, region=self.region)
        peer.codes[code][1]["private_references"] = dict(
            ticket_sha256=sha(self.ticket), session_sha256=sha(self.session_input),
            session=self.session, cookie=self.cookie,
        )
        return code

    async def check_restart(self, command, enable, login, binding, digest):
        async def reopen():
            await enable(False)
            await enable(True)
        self.reopen = reopen
        return await self.observe(command, self.peer, binding, digest)

    def rows(self, who):
        state = sys.modules["sayu_player_fixture_state"]
        identity, = [v for k, v in state.identities.items() if k.endswith(":" + who)]
        owner, adapter = identity["actor_id"], identity["adapter_id"]
        db = self.profile / "orm" / (sha(json.dumps([adapter, owner], ensure_ascii=True)) + ".sqlite3")
        if not db.exists():
            return []
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='gsuser'").fetchone():
                return []
            role = "uid" if self.game == "genshin" else "sr_uid"
            rows = conn.execute(
                f"SELECT user_id,bot_id,{role},mys_id,cookie,stoken FROM gsuser"
            ).fetchall()
        for row in rows:
            assert row == (owner, adapter, UID, ACCOUNT, self.serialized,
                           f"stuid={ACCOUNT};stoken={self.stored_session}")
        return [True for _ in rows]

    async def observe(self, command, peer, binding, digest):
        name = "login_ticket" if self.input_kind == "ticket" else "stoken"
        value = self.ticket if self.input_kind == "ticket" else self.session_input
        def intake(account, submitted):
            return "core添加 " + f"account_id={account};{name}={submitted}"

        async def call(text, who="alice"):
            result = await command(text, who)
            assert all(v not in repr(result) for v in (self.ticket, self.session_input, self.session, self.cookie))
            return result

        for who in ("alice", "bob"):
            assert (await call(self.prefix + "绑定UID " + UID, who)).status.value == "success"
        for who, account, submitted in (("bob", ACCOUNT, value), ("alice", ACCOUNT, value + "x"),
                                         ("alice", str(int(ACCOUNT) + 1), value)):
            denied = await call(intake(account, submitted), who)
            assert denied.status.value == "error" and not self.rows(who) and not peer.receipts
        native_projection = await self.native_exchange.run(peer)
        result = await call(intake(ACCOUNT, value))
        if self.expect_exchange_denied:
            assert result.status.value == "error" and result.error.code.value == "unsupported"
            assert not peer.receipts and not self.rows("alice") and not self.rows("bob")
            return dict(
                package=digest, worker=binding[2], snapshot=binding[4],
                exchange_input=self.input_kind, old_grant_denied=True,
                resource_reads=0, owner_rows=0, other_rows=0,
            )
        assert result.status.value == "success", ("intake", result.status.value, getattr(result.error, "code", None))
        if hasattr(result, "command_reply"):
            private_frame_image(result)
        else:
            assert [b.kind for b in result.document.ordered_blocks] == ["image"]
        assert self.rows("alice") == [True] and not self.rows("bob")
        projections = self.profile / "exchange-projections.jsonl"
        observed = [json.loads(row) for row in projections.read_text().splitlines()]
        assert observed == [[key, value] for key, value in native_projection.items()]
        assert peer.receipts == [(stage, self.card, (("uid", ACCOUNT),)) for stage in ("material", "resource")]
        await self.reopen()
        assert self.rows("alice") == [True]
        reply = await call(self.prefix + "当前状态")
        assert reply.status.value == "success", ("daily", reply.status.value, getattr(reply.error, "code", None))
        if hasattr(reply, "command_reply"):
            text = private_text(reply)
            (native,) = self.original["parts"]
            assert text == native["text"]
        else:
            pieces = []
            for block in reply.document.ordered_blocks:
                if block.kind == "text":
                    pieces.append(block.text)
                elif block.kind == "table":
                    pieces.extend([*block.columns, *(str(cell) for row in block.rows for cell in row)])
            text = "".join(pieces)
            native = "".join(part.get("text", "") for part in self.original["parts"]).replace("\n", "").strip()
            assert text.strip() == native
        assert peer.receipts[-1] == ("resource", self.path, (("role_id", UID), ("server", self.region)))
        if self.game == "starrail":
            intent = json.loads((self.profile / "signature-boundary.json").read_bytes())
            assert self.native_exchange.controlled_proof_type == "str"
            assert intent == {"worker_type": "_IssuerProofIntent", "str": "Unsupported", "serialize": "Unsupported"}
            self.rejected_device = True
            mark = len(peer.receipts)
            assert (await call(self.prefix + "当前状态")).status.value == "error"
            assert [r[0] for r in peer.receipts[mark:]] == ["material"]
        before = len(peer.receipts)
        assert (await call("fixture-revoke")).status.value == "success"
        assert (await call(intake(ACCOUNT, value))).status.value == "error"
        assert (await call(self.prefix + "当前状态")).status.value == "error"
        assert len(peer.receipts) == before
        return dict(
            package=digest, worker=binding[2], snapshot=binding[4], game=self.game,
            exchange_input=self.input_kind, role_card_get=1, original_daily_get=1,
            original_daily_text=text, owner_rows=len(self.rows("alice")), other_rows=len(self.rows("bob")),
            invalid_input_reads=0, other_account_reads=0, revoked_reads=0,
            issuer_device_mismatch_blocked=self.game == "starrail", credential_fields=list(self.cookies),
            same_issuer_private_references_persisted_and_delivered=True, upstream_account_service=False,
            same_input_original_api_returns=list(native_projection),
            native_comparison_transport="loopback TLS issuer", native_public_signature_equivalent=False,
            module_disabled_reopened_with_retained_grant=True,
        )


def main():
    if sys.argv[1:2] == ["--worker-child"]:
        from contracts.delivery.player_delivery_contract import offline_worker

        archive, source, data = sys.argv[2:]
        def profile(frame, event, value):
            if (event == "return" and type(value) is dict
                    and frame.f_globals.get("__name__") == "plugin_account_intake"
                    and frame.f_code.co_name in {"get_stoken_by_login_ticket", "get_cookie_token_by_stoken"}):
                with (Path(data) / "exchange-projections.jsonl").open("a", encoding="ascii") as f:
                    f.write(json.dumps([frame.f_code.co_name, fingerprint(value)]) + "\n")
            if (event == "return" and frame.f_globals.get("__name__") == "plugin_mys"
                    and frame.f_code.co_name == "_overseas_proof_intent" and value is not None):
                import pickle

                receipt = {"worker_type": type(value).__name__}
                for key, operation in (("str", str), ("serialize", pickle.dumps)):
                    try:
                        operation(value)
                    except Exception as exc:
                        receipt[key] = type(exc).__name__
                (Path(data) / "signature-boundary.json").write_text(json.dumps(receipt), encoding="ascii")
        sys.setprofile(profile)
        try:
            offline_worker(archive, source, data)
        finally:
            sys.setprofile(None)
        return
    p = argparse.ArgumentParser(description=__doc__)
    for arg in ("core", "package", "native", "output"):
        p.add_argument("--" + arg, type=Path, required=True)
    p.add_argument("--sha256", required=True)
    p.add_argument("--expect-exchange-denied", action="store_true",
                   help="Require the newer worker to reject a static-reference grant")
    p.add_argument("--core-commit", required=True, help="Full Git commit of the clean Core checkout")
    add_core_archive_options(p)
    p.add_argument("--reference-source", type=Path, required=True, help="Pinned source used only for method comparison")
    p.add_argument("--profile", choices=("genshin", "starrail"), required=True)
    p.add_argument("--kind", choices=("ticket", "session"), required=True)
    args = p.parse_args()
    args.source = "sayu_player_os"
    core_head = subprocess.check_output(["git", "-C", str(args.core), "rev-parse", "HEAD"], text=True).strip()
    assert args.core_commit == core_head and len(core_head) == 40
    assert subprocess.run(["git", "-C", str(args.core), "diff", "--quiet", "HEAD"]).returncode == 0
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
        root = Path(directory)
        result = asyncio.run(check(args, root, Scenario(args, root)))
    result["core_commit"] = core_head
    if args.core_archive_sha256:
        from zipfile import ZipFile

        with ZipFile(args.core_archive) as core:
            services = core.read("yomihime_game_link_sdk/services.py")
        result["core_archive_sha256"] = args.core_archive_sha256
    else:
        services = (args.core / "yomihime_game_link_sdk/services.py").read_bytes()
    result["sdk_services_sha256"] = hashlib.sha256(services).hexdigest()
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
