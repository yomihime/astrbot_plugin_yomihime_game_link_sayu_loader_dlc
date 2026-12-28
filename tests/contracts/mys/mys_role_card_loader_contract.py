"""Compare a frozen worker's public API against the native role-card oracle over TLS."""

import argparse
import asyncio
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.mys.mys_role_card_contract import (
    DEFAULT_GAME, ENROLLED_GAME, account_test_device, application_constants,
    device_boundary_case, enrolled_device, header_observation, role_cases,
)
from contracts.support.reference import COMMIT
from contracts.delivery.player_delivery_contract import ROOT, add_paired_options, check, observe_read_reuse, private_text


@dataclass
class Scenario:
    name: str
    overseas: bool
    payload: dict
    expected: object
    account: str
    native_headers: dict
    policy: str
    native_requests: int
    token: str = "local-test-input"

    def delivery_options(self):
        if self.policy == "baseline":
            return {}
        from ygl_test_subject.services.player_delivery import PlayerApplicationHeaders

        return {"account_headers": PlayerApplicationHeaders(
            constants=tuple(application_constants(self.overseas).items()), issuer_device=True
        )}

    def watch_peer(self, stack, core):
        from tests.fixtures import player_delivery

        assert Path(player_delivery.__file__).resolve().is_relative_to(core.resolve())
        self.core_files = {
            path: sha256((core / path).read_bytes()).hexdigest() for path in (
                "services/player_delivery.py", "services/player_source.py",
                "services/module_services.py", "tests/fixtures/player_delivery.py",
            )
        }
        self.reuse = observe_read_reuse(stack)
        self.arrivals = []
        self.resource_headers = []
        peer_type = player_delivery.PlayerPeer

        def watch(stage, original):
            async def observed(peer, request):
                self.arrivals.append(stage)
                if stage == "resource":
                    device = enrolled_device(self.account) if self.name == ENROLLED_GAME else {
                        "id": "fixture-existing-device", "fp": "fixture-existing-fp",
                    }
                    self.resource_headers.append(header_observation(
                        request.headers, self.overseas, device["id"], device["fp"], self.account
                    ))
                return await original(peer, request)
            return observed

        for stage in ("login", "issue", "resource"):
            stack.enter_context(patch.object(peer_type, stage, watch(stage, getattr(peer_type, stage))))

    def test_plugin(self, root):
        # The frozen PYZ gets a separate test plugin in its normal source argument.
        source = root / "fixture-source"
        package = source / "GenshinUID"
        package.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / "tests/player_fixture/role_card_plugin.py", package / "__init__.py")
        return str(source)

    async def observe(self, command, peer, binding, digest):
        zone = "os" if self.overseas else "cn"
        if self.policy == "account-application":
            def issue_test_device(subject):
                assert subject == self.account
                return enrolled_device(subject) if self.name == ENROLLED_GAME else account_test_device(subject)
            peer.device_for_account = issue_test_device
        before = len(peer.receipts)
        assert self.arrivals == ["login"] and not self.resource_headers
        if self.name in (DEFAULT_GAME, ENROLLED_GAME):
            mode = "seed_enrolled" if self.name == ENROLLED_GAME else "seed_device"
            seed = await command(f"rolefixture {self.account} {zone} {mode}")
            if hasattr(seed, "command_reply"):
                assert private_text(seed) == "role fixture confirmed stored device"
            else:
                assert seed.status.value == "success" and any(
                    block.kind == "text" and "role fixture confirmed stored device" in block.text
                    for block in seed.document.ordered_blocks
                )
        result = await command(f"rolefixture {self.account} {zone} {self.name}")
        if self.name == DEFAULT_GAME or self.name == ENROLLED_GAME and self.policy == "baseline":
            code = result.error.code.value if result.error else None
            if (result.status.value, code) != ("error", "unsupported"):
                # Frozen negative controls can return a business code. Expose only
                # whether it was the known -51, never the payload or error text.
                if getattr(result, "command_reply", None) is not None:
                    minus_51 = any(
                        part.kind == "text" and "role-result=-51" in part.data
                        for frame in result.command_reply.frames for part in frame
                    )
                else:
                    blocks = getattr(result.document, "ordered_blocks", ())
                    minus_51 = any(b.kind == "text" and "role-result=-51" in b.text for b in blocks)
                raise AssertionError((self.name, result.status.value, code, minus_51, self.arrivals))
            assert self.arrivals == ["login"] and not self.resource_headers
            assert len(peer.receipts) == before
            return dict(case=self.name, result="unsupported", territory=zone, resource_requests=0,
                        after_login_tls_arrivals=[], native_headers=self.native_headers,
                        stored_device_verified=True, native_equivalent=False, worker=binding[2], package=digest)
        assert result.status.value == "success", (self.name, result.status.value)
        if hasattr(result, "command_reply"):
            raw = private_text(result)
            assert raw.startswith("role-result=")
        else:
            blocks = result.document.ordered_blocks
            texts = [block.text for block in blocks if block.kind == "text"]
            raw, = [value for value in texts if "role-result=" in value]
        value = json.loads(raw.split("role-result=", 1)[1])
        assert value == self.expected
        path = "/game_record/card/wapi/getGameRecordCard"
        expected_query = (("uid", self.account),)
        requests = peer.receipts[before:]
        assert requests == [
            ("material", path, expected_query), ("resource", path, expected_query)
        ] * self.native_requests, (self.name, requests)
        assert self.arrivals == ["login"] + ["issue", "resource"] * self.native_requests
        repeated = self.name in {"cn", "os", "stored", "error", "alternate_error", "subclass", "argument_keys"}
        assert self.reuse == ([True] * self.native_requests if repeated else []), (self.name, self.reuse)
        headers = self.resource_headers[0]
        assert self.resource_headers == [headers] * self.native_requests
        received, native = set(headers["present"]), set(self.native_headers["present"])
        assert {"ds", "cookie"} <= received
        extra = received - native
        assert extra <= {"accept", "accept-encoding", "host", "connection"}
        if self.policy == "account-application":
            assert not native - received
            device_check = (
                "stored_test_device_matches" if self.name == ENROLLED_GAME else "issuer_account_device_matches"
            )
            for field in ("native_static_matches", device_check):
                assert all(self.native_headers[field].values())
                assert headers[field] == self.native_headers[field]
            assert len(peer.application_receipts) == self.native_requests
        else:
            assert not any(headers["native_static_matches"].values())
            assert not any(headers["issuer_account_device_matches"].values())
            assert "x-rpc-device_id" not in received and "x-rpc-device_fp" not in received
        return dict(case=self.name, result=value, territory=zone, resource_requests=self.native_requests,
                    reuse_checks=len(self.reuse), credential_and_proof_verified=True, worker=binding[2], package=digest,
                    native_headers=self.native_headers, tls_received_headers=headers,
                    only_native_header_names=sorted(native-received), only_tls_header_names=sorted(received-native))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--native", type=Path, required=True, help="native package session receipt")
    parser.add_argument("--oracle", type=Path, required=True, help="native role-card receipt")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--case", type=int)
    parser.add_argument("--policy", choices=("baseline", "account-application"), default="account-application")
    add_paired_options(parser)
    parser.set_defaults(current=True)
    args = parser.parse_args()
    cases = [*role_cases(), device_boundary_case()]
    oracle = json.loads(args.oracle.read_bytes())
    assert oracle["reference"] == COMMIT
    assert oracle["oracle_script_sha256"] == sha256(
        (ROOT / "tests/contracts/mys/mys_role_card_contract.py").read_bytes()
    ).hexdigest()
    assert oracle["fixture_sha256"] == sha256(
        (ROOT / "tests/player_fixture/role_card_plugin.py").read_bytes()
    ).hexdigest()
    if args.case is not None:
        expected = [*oracle["calls"], oracle["device_boundary"]][args.case]
        scenario = Scenario(*cases[args.case], str(700000000 + args.case), expected["headers"],
                            args.policy, expected["requests"])
        assert expected["case"] == scenario.name and expected["result"] == scenario.expected
        args.source = "sayu_player_os" if scenario.overseas else "sayu_player_cn"
        args.profile = "genshin"
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            result = asyncio.run(check(args, Path(folder), scenario))
        result["host_policy"] = args.policy
        result["core_files_sha256"] = scenario.core_files
        args.output.write_text(json.dumps(result), encoding="utf8")
        return
    results = []
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
        for index in range(len(cases)):
            out = Path(folder) / f"{index}.json"
            subprocess.run([sys.executable, "-IB", "-X", "utf8", __file__, *sys.argv[1:],
                            "--case", str(index), "--output", str(out)], check=True, timeout=180)
            results.append(json.loads(out.read_bytes()))
    args.output.write_text(json.dumps({"calls": results[:-1], "device_boundary": results[-1]}, indent=2),
                           encoding="utf8")


if __name__ == "__main__":
    main()
