"""Compare stored GsUser credential reads across two processes on each side.

Run with --worker, --worker-sha256, --loader-python, --native-python and --output.
All inputs are synthetic. Receipts contain only field equality and row selection.
"""

import argparse
import asyncio
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.reference import COMMIT as REFERENCE_COMMIT, REFERENCE, copy_reference
from contracts.support.native_contract import offline


async def observe(side, phase, worker):
    sys.addaudithook(offline)
    work = Path.cwd()
    if side == "native":
        sys.path.insert(0, str(work))
        from gsuid_core.utils.database import base_models
        from gsuid_core.utils.database.models import GsUser

        await base_models.init_database()
        if phase == "write":
            async with base_models.engine.begin() as conn:
                await conn.run_sync(GsUser.__table__.create, checkfirst=True)

        def owner(actor, adapter):
            return nullcontext()
    else:
        sys.path.insert(0, str(worker))
        from plugin_bindings import binding_scope
        from plugin_runtime import PluginRuntime
        from sayu_compat import install
        from service_settings import management_scope

        data = work / "private"
        data.mkdir(exist_ok=True)
        install("AccountProbe", "ap", data, source_root=work)
        runtime = PluginRuntime(data)
        runtime.install(work, "AccountProbe")
        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()
        from gsuid_core.utils.database.models import GsUser

        def owner(actor, adapter):
            return binding_scope(
                actor, adapter, True, preferences=True, uid_write=True, account_records=True,
                subscription_event=("receiver", "message"),
            )

    seen = {}

    async def read(actor, adapter, uid, *, cookie=None, session=None):
        assert await GsUser.get_user_attr(actor, adapter, "uid") == uid
        assert await GsUser.get_user_cookie_by_user_id(actor, adapter) == cookie
        assert await GsUser.get_user_stoken_by_user_id(actor, adapter) == session
        try:
            missing = await GsUser.get_user_attr(
                actor, adapter, "fixture_missing_column"
            )
        except AttributeError:
            assert uid is not None
            unknown_attribute = "AttributeError"
        else:
            assert uid is None and missing is None
            unknown_attribute = "no_row"
        return {"stored_fields_matched": True, "unknown_attribute": unknown_attribute}

    roles = [
        ("first", "actor", "x", "101"),
        ("second", "actor", "x", "102"),
        ("other_actor", "other", "x", "103"),
        ("other_adapter", "actor", "y", "104"),
    ]
    if phase == "write":
        with owner("actor", "x"):
            seen["empty"] = await read("actor", "x", None)
            assert await GsUser.user_exists("101", "gs") is False
            assert await GsUser.cookie_validate("101", "gs") is True
        for name, actor, adapter, uid in roles:
            with owner(actor, adapter):
                await GsUser.full_insert_data(
                    user_id=actor,
                    bot_id=adapter,
                    uid=uid,
                    sr_uid="102" if name == "first" else None,
                    cookie="fixture-cookie-" + name,
                    stoken="fixture-session-" + name,
                )
        with owner("actor", "x"):
            assert await GsUser.user_exists("101", "gs") is True
            assert await GsUser.cookie_validate("101", "gs") is True
            assert await GsUser.mark_invalid("fixture-cookie-first", "expired") is True

    for name, actor, adapter, uid in (roles[0], roles[2], roles[3]):
        with owner(actor, adapter):
            seen[name] = await read(
                actor,
                adapter,
                uid,
                cookie="fixture-cookie-" + name,
                session="fixture-session-" + name,
            )
            # Native omits the adapter predicate in this particular overload.
            expected = "first" if side == "native" and name == "other_adapter" else name
            actual = await GsUser.get_user_attr_by_user_id(actor, "stoken")
            assert actual == "fixture-session-" + expected
            seen[name + "_implicit_adapter"] = expected
    with owner("actor", "x"):
        assert await GsUser.cookie_validate("101", "gs") is False
        seen["expired_first_still_selected"] = True
        # The same role number belongs to different rows in the two games.
        for game, role in ((None, "second"), ("gs", "second"), ("sr", "first")):
            row = await GsUser.select_data_by_uid("102", game)
            assert row.uid == ("101" if game == "sr" else "102")
            assert await GsUser.get_user_attr_by_uid("102", "bot_id", game) == "x"
            cookie = await GsUser.get_user_cookie_by_uid("102", game)
            session = await GsUser.get_user_stoken_by_uid("102", game)
            assert (cookie, session) == (
                "fixture-cookie-" + role,
                "fixture-session-" + role,
            )
        for method in (
            GsUser.select_data_by_uid,
            GsUser.get_user_cookie_by_uid,
            GsUser.get_user_stoken_by_uid,
        ):
            assert await method("missing-role", "sr") is None
        assert (
            await GsUser.get_user_attr_by_uid(
                "missing-role", "fixture_missing_column", "sr"
            )
            is None
        )
        seen["game_scoped_role_selection"] = True
        if phase == "reopen":
            await GsUser.update_data_by_uid_without_bot_id(
                "101", "gs", cookie="", stoken=None
            )
            await read("actor", "x", "101", cookie="", session=None)
            assert await GsUser.delete_user_data_by_uid("101", "gs") is True
            assert await GsUser.user_exists("101", "gs") is False
            await read(
                "actor",
                "x",
                "102",
                cookie="fixture-cookie-second",
                session="fixture-session-second",
            )
            assert await GsUser.cookie_validate("102", "gs") is True
            seen["empty_cookie_null_session_then_next_row"] = True
    if side == "native":
        await base_models.engine.dispose()
    else:
        await runtime.stop()
    return seen


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("worker", "output"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--loader-python", type=Path)
    p.add_argument("--native-python", type=Path, default=Path(sys.executable))
    p.add_argument("--worker-sha256", required=True)
    p.add_argument("--reference", type=Path, default=REFERENCE)
    p.add_argument("--child", choices=("native", "loader"))
    p.add_argument("--phase", choices=("write", "reopen"))
    args = p.parse_args()
    if bool(args.child) != bool(args.phase):
        p.error("--child and --phase must be specified together")
    if not args.child and not args.loader_python:
        p.error("provide the frozen worker's --loader-python interpreter")
    worker = args.worker.resolve()
    if hashlib.sha256(worker.read_bytes()).hexdigest() != args.worker_sha256:
        raise ValueError("worker hash mismatch")
    if args.child:
        result = asyncio.run(observe(args.child, args.phase, worker))
    else:
        result = {"reference": REFERENCE_COMMIT, "worker": args.worker_sha256}
        with tempfile.TemporaryDirectory(prefix="stored-user-") as tmp:
            root = Path(tmp)
            result["reference_files"] = copy_reference(
                args.reference.resolve(), root / "native"
            )
            (root / "loader").mkdir()
            for side, exe in (
                ("native", args.native_python),
                ("loader", args.loader_python),
            ):
                result[side] = {}
                for phase in ("write", "reopen"):
                    output = root / f"{side}-{phase}.json"
                    subprocess.run(
                        [
                            str(exe.resolve()),
                            "-IB",
                            "-X",
                            "utf8",
                            __file__,
                            "--worker",
                            str(worker),
                            "--worker-sha256",
                            args.worker_sha256,
                            "--output",
                            str(output),
                            "--child",
                            side,
                            "--phase",
                            phase,
                        ],
                        cwd=root / side,
                        check=True,
                        timeout=90,
                    )
                    result[side][phase] = json.loads(output.read_bytes())
        for phase in ("write", "reopen"):
            native = result["native"][phase]
            loader = result["loader"][phase]
            differences = {
                key
                for key in native.keys() | loader.keys()
                if native.get(key) != loader.get(key)
            }
            if differences != {"other_adapter_implicit_adapter"}:
                raise ValueError(
                    f"unexpected stored-user differences in {phase}: {differences}"
                )
    args.output.write_text(json.dumps(result, indent=2), "utf8")


if __name__ == "__main__":
    main()
