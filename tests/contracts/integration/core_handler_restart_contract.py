"""Exercise one SDK-installed handler across real Core disable and re-enable."""

import argparse
import asyncio
from contextlib import contextmanager
import json
from pathlib import Path
import sys
import tempfile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.mys.mys_package_session_fixture import ACCOUNT, COOKIE, UID
from contracts.delivery.player_delivery_contract import ROOT, check


@contextmanager
def observe_handler(entries):
    """Record identity at the packaged Command.invoke entry without changing dispatch."""
    from sayu_loader.sayu.module import Command

    code = Command.invoke.__code__
    previous = sys.getprofile()

    def observe(frame, event, arg):
        if event == "call" and frame.f_code is code:
            handler = frame.f_locals["self"]
            value = (handler, handler.module, handler.module.revision)
            if value not in entries:
                entries.append(value)

    sys.setprofile(observe)
    try:
        yield
    finally:
        sys.setprofile(previous)


class Scenario:
    account = ACCOUNT
    token = COOKIE
    overseas = True
    payload = {}

    def __init__(self, expect_cached_rejection):
        self.expect_cached_rejection = expect_cached_rejection

    def test_plugin(self, generation):
        return generation / "source"

    async def check_restart(self, command, enable, login, binding, digest):
        before, disabled, after = [], [], []
        with observe_handler(before):
            initial = await command("sr绑定UID " + UID)
        assert initial.status.value == "success" and len(before) == 1
        assert any(f"绑定UID{UID}成功" in block.text for block in initial.document.ordered_blocks
                   if block.kind == "text")
        assert (await command("fixture-revoke")).status.value == "success"
        await enable(False)
        with observe_handler(disabled):
            try:
                await command("sr解绑UID " + UID)
            except PermissionError as denied:
                assert str(denied) == "module is disabled"
            else:
                raise AssertionError("Core admitted a disabled module")
        assert not disabled
        await enable(True)
        await login()
        with observe_handler(after):
            result = await command("sr解绑UID " + UID)
        assert len(after) == 1
        assert after[0][0] is before[0][0] and after[0][1] is before[0][1]
        assert after[0][2] > before[0][2]
        if self.expect_cached_rejection:
            assert result.status.value == "error" and result.error.code.value == "unknown"
        else:
            assert result.status.value == "success"
            assert any(f"删除UID{UID}成功" in block.text for block in result.document.ordered_blocks
                       if block.kind == "text")
        return dict(package=digest, worker=binding[2], snapshot=binding[4],
                    initial_bind="success", disabled_invocations=len(disabled),
                    disabled_result="PermissionError: module is disabled", same_handler=True, same_module=True,
                    revisions=[before[0][2], after[0][2]], reauthorized=True,
                    after_restart=result.error.code.value if result.error else result.status.value)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--native", type=Path, required=True, help="original Star Rail session receipt")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--expect-cached-rejection", action="store_true",
                        help="verify the historical failure on a known affected candidate")
    args = parser.parse_args()
    args.profile, args.source = "starrail", "sayu_player_os"
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        result = asyncio.run(check(args, Path(folder), Scenario(args.expect_cached_rejection)))
    args.output.write_text(json.dumps(result, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
