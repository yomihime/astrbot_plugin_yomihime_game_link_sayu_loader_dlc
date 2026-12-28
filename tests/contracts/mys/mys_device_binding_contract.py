"""Compare the native private device handler and an already approved device.

Collect --mode native --mys-stored for each profile, then --native with the
same profile and frozen Core and DLC. Only the remote service is controlled.
"""

import argparse
import asyncio
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.mys.fixture_role_ids import NOTE_DEVICE, NOTE_FP, NOTE_PROFILE
from contracts.mys.mys_device_contract import ACCOUNT, TOKEN, Device, message, native_main
from contracts.support.reference import COMMIT as REFERENCE_COMMIT, verified_cases
from contracts.delivery.player_delivery_contract import ROOT, add_core_archive_options, check, private_text


def device_command(prefix, camel=False):
    data = {"fp": NOTE_FP, "deviceId" if camel else "device_id": NOTE_DEVICE,
            "deviceInfo" if camel else "device_info": NOTE_PROFILE}
    return prefix + " " + json.dumps(data, separators=(",", ":"))


CASES = [
    ("profile_empty", "A", "fixtureprofile read"),
    ("profile_create", "A", "fixtureprofile First"),
    ("profile_update", "A", "fixtureprofile Second"),
    ("profile_check", "A", "fixtureprofile read"),
    ("profile_other", "B", "fixtureprofile read"),
    ("aliases", "A", message("aliases")),
    ("invalid", "A", "core设备登录 {"),
    ("empty", "B", device_command("mys设备登陆", True)),
    ("empty_read", "B", message("stored")),
    ("seed", "A", "fixtureledgerrole " + ACCOUNT),
    ("prepare", "A", message("prepare")),
    ("rotate", "A", message("rotate")),
    ("accepted", "A", device_command("core绑定设备")),
    ("saved", "A", message("stored")),
    ("renew", "A", message("renew")),
    ("replace", "A", message("rotate")),
    ("refused", "A", device_command("mys绑定设备", True)),
    ("reopened", "A", message("stored")),
    ("other", "B", message("stored")),
    ("share", "A", message("share")),
    ("again", "A", message("renew")),
    ("old", "A", message("rotate")),
    ("shared", "A", device_command("core设备登录", True)),
    ("both", "A", message("both")),
    ("isolated", "B", message("both")),
]
HANDLER = "gsuid_core.buildin_plugins.core_command.user_login.send_add_device_msg"


def baseline(raw, profile):
    rows = verified_cases(raw, profile)
    expected = {}
    for (label, actor, text), row in zip(CASES, rows, strict=True):
        assert row["case"] == label and row["actor"] == actor
        assert row["input"] == text and row["adapter"] == "test-platform-1"
        assert not row["external_http"]
        if label in ("share", "again", "old", "shared", "both", "isolated"):
            credentials = row["state"]["credential_rows"]
            assert len(credentials) == 2 and all(r[0] == "A" for r in credentials)
            assert sum(r[1] is None for r in credentials) == int(profile == "starrail")
        if label in ("accepted", "refused", "invalid", "empty", "shared"):
            assert row["executed_handlers"] == [HANDLER], label
        elif label.startswith("profile_"):
            assert row["executed_handlers"] == ["<run_path>.profile_settings"], label
        elif label != "seed":
            assert row["executed_handlers"] == ["<run_path>.direct_device"], label
        requests = []
        if label in ("prepare", "renew", "again"):
            requests = ["cookie"]
        if label in ("accepted", "refused", "shared"):
            code = -777 if label == "refused" else 0
            requests = [["device_login", code]] if code else [["device_login", 0], ["device_save", 0]]
        # Native submits one pair per row. Core reuses confirmed receipts
        # for the second identical operation within a single grant.
        assert row["http_details"] == requests * (2 if label == "shared" else 1), label
        (part,) = row["parts"]
        expected[label] = (part["text"], requests)
    assert expected["invalid"][0] == "绑定格式错误..."
    assert all(expected[k][0] == "设备绑定成功!" for k in ("accepted", "shared"))
    assert "还没有绑定Cookie/Stoken" in expected["empty"][0]
    assert "retcode=-777" in expected["refused"][0]
    assert expected["saved"][0] == expected["reopened"][0] == "stored device matched"
    assert expected["empty_read"][0] == expected["other"][0] == "no private row"
    assert expected["aliases"][0] == "device fields matched"
    assert expected["share"][0] == "second role added"
    assert expected["both"][0] == "two roles matched"
    assert expected["isolated"][0] == "no private row"
    assert expected["profile_empty"][0] == expected["profile_other"][0] == "no profile"
    assert expected["profile_create"][0] == "profile First ja"
    assert expected["profile_update"][0] == expected["profile_check"][0] == "profile Second ja"
    return expected


class Binding(Device):
    def __init__(self, root, profile, expected):
        super().__init__(root, profile, credential=f"stuid={ACCOUNT};stoken={TOKEN}")
        self.mode = "accepted"
        self.expected = expected

    async def check_restart(self, command, enable, login, binding, package):
        async def authorize(mode):
            self.mode = mode
            assert (await command("fixture-revoke")).status.value == "success"
            await login()

        async def restart():
            await enable(False)
            await enable(True)

        for label, actor, text in CASES:
            if label == "renew":
                await authorize("refused")
            if label == "again":
                await authorize("shared")
            if label in ("saved", "reopened", "both", "profile_check"):
                await restart()
            before = len(self.calls)
            count = len(getattr(self, "deliveries", self.messages))
            result = await command(text, "alice" if actor == "A" else "bob")
            assert self.route.status.value == "sent" and self.route.receipt is not None
            reply, requests = self.expected[label]
            if hasattr(result, "command_reply"):
                assert len(self.deliveries) == count + 1
                assert private_text(result) == reply, label
            else:
                assert result.status.value == "success" and result.document.privacy.value == "private", label
                (rendered,) = self.messages[count:]
                assert rendered.text == f"Sayu Loader\n{self.key}\n" + reply, label
            assert self.calls[before:] == requests, label

        # Prove this exact session can reuse the confirmed result before
        # changing any sibling. A denied Cookie selector proves nothing here.
        before = len(self.calls)
        assert private_text(await command(message("session"))).endswith(json.dumps([{"retcode": 0}, True]))
        assert len(self.calls) == before
        for action in ("subject", "different", "missing"):
            assert (await command(message(action))).status.value == "success", action
            assert (await command(message("session"))).status.value == "error", action
            assert (await command(message("restore"))).status.value == "success"
        assert len(self.calls) == before

        # Race the other role, never the one used for the direct API call.
        await authorize("race")
        assert (await command(message("prepare"))).status.value == "success"
        assert (await command(message("secondary"))).status.value == "success"
        before = len(self.calls)
        assert (await command(message("session"))).status.value == "error"
        assert self.calls[before:] == [["device_login", 0]]
        assert private_text(await command(message("both"))) == "two roles matched"

        # A lost confirmation must not become an upstream success message.
        # The upstream implementation has already written the local row by then.
        await authorize("unknown")
        assert (await command(message("prepare"))).status.value == "success"
        assert (await command(message("rotate"))).status.value == "success"
        start = len(self.calls)
        for attempt in range(2):
            if attempt:
                await restart()
            reply = await command(device_command("core设备登陆"))
            assert reply.status.value == "error"
            assert len(self.calls) == start + 1 and self.calls[-1] == ["device_login", 0]
            assert private_text(await command(message("both"))) == "two roles matched"
        return dict(
            package=package, worker=binding[2], snapshot=binding[4],
            matched=[step[0] for step in CASES], profile=self.key,
            empty_and_refused_match=True, owner_isolated=True,
            confirmed_pairs=2, refused_before_save=True, unknown_login_attempts=1, unknown_saves=0,
            shared_native_pairs=2, shared_issuer_pairs=1, denied_conflicts=3,
            secondary_change_stopped_save=True,
            written_before_exchange=True,
        )


def main():
    if "--mode" in sys.argv:
        return native_main(script=__file__, cases=CASES, callbacks=("send_add_device_msg", "profile_settings"))
    parser = argparse.ArgumentParser(description=__doc__)
    add_core_archive_options(parser)
    for name in ("core", "package", "native", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--core-commit", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--profile", choices=("genshin", "starrail"), required=True)
    args = parser.parse_args()
    raw = args.native.read_bytes()
    with tempfile.TemporaryDirectory(dir=ROOT / ".sayu-local") as folder:
        root = Path(folder)
        case = Binding(root, args.profile, baseline(raw, args.profile))
        args.source = case.source
        report = asyncio.run(check(args, root, case))
    report.update(native_sha256=sha256(raw).hexdigest(), core=args.core_commit,
                  core_archive=args.core_archive_sha256, reference=REFERENCE_COMMIT)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
