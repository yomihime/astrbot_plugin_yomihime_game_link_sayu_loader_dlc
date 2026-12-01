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

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mys_role_card_contract import role_cases
from player_delivery_contract import ROOT, check


@dataclass
class Scenario:
    name: str
    overseas: bool
    payload: dict
    expected: object
    account: str
    token: str = "local-test-input"

    def test_plugin(self, root):
        # The frozen PYZ gets a separate test plugin in its normal source argument.
        source = root / "fixture-source"
        package = source / "GenshinUID"
        package.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / "tests/player_fixture/role_card_plugin.py", package / "__init__.py")
        return str(source)

    async def observe(self, command, peer, binding, digest):
        zone = "os" if self.overseas else "cn"
        mode = "stored" if self.name == "stored" else "explicit"
        before = len(peer.receipts)
        result = await command(f"rolefixture {self.account} {zone} {mode}")
        assert result.status.value == "success", (self.name, result.status.value)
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
        ], (self.name, requests)
        return dict(case=self.name, result=value, territory=zone, resource_requests=1,
                    credential_and_proof_verified=True, worker=binding[2], package=digest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--native", type=Path, required=True, help="native package session receipt")
    parser.add_argument("--oracle", type=Path, required=True, help="native role-card receipt")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--case", type=int)
    args = parser.parse_args()
    cases = role_cases()
    oracle = json.loads(args.oracle.read_bytes())
    assert oracle["oracle_script_sha256"] == sha256(
        (ROOT / "scripts/mys_role_card_contract.py").read_bytes()
    ).hexdigest()
    if args.case is not None:
        scenario = Scenario(*cases[args.case], str(700000000 + args.case))
        expected = oracle["calls"][args.case]
        assert expected["case"] == scenario.name and expected["result"] == scenario.expected
        args.source = "sayu_player_os" if scenario.overseas else "sayu_player_cn"
        args.profile = "genshin"
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            result = asyncio.run(check(args, Path(folder), scenario))
        args.output.write_text(json.dumps(result), encoding="utf8")
        return
    results = []
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
        for index in range(len(cases)):
            out = Path(folder) / f"{index}.json"
            subprocess.run([sys.executable, "-IB", "-X", "utf8", __file__, *sys.argv[1:],
                            "--case", str(index), "--output", str(out)], check=True, timeout=180)
            results.append(json.loads(out.read_bytes()))
    args.output.write_text(json.dumps(results, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
