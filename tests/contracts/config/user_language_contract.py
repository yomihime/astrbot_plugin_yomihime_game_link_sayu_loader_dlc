"""Compare CoreUser language storage and event-local translation across two generations."""

import argparse
import asyncio
from contextlib import nullcontext
from functools import partial
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from build_local import worker_archive  # noqa: E402
from contracts.support.reference import COMMIT as REFERENCE_COMMIT, REFERENCE, copy_reference  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402


async def observe_call_bot(make_bot):
    from gsuid_core.bot import call_bot

    def missing():
        try:
            call_bot()
        except ValueError as exc:
            return str(exc)
        raise AssertionError("unexpected Bot outside the handler stack")

    async def find_after_await():
        await asyncio.sleep(0)
        return call_bot()

    async def nearest(first, second):
        return await find_after_await() is first

    async def by_keyword(*, target):
        return await find_after_await() is target

    def args_only(*args, **kwargs):
        return missing()

    async def child_without_bot():
        return missing()

    async def handler(bot):
        inner = make_bot("inner")
        return {
            "self": await find_after_await() is bot,
            "nearest": await nearest(inner, bot),
            "keyword_only": await by_keyword(target=inner),
            "detached": await asyncio.create_task(child_without_bot()),
            "thread": await asyncio.to_thread(missing),
        }

    async def error_translation(bot):
        return await call_bot().t(
            "[mys_request] 请求错误, 请联系Bot主人检查控制台! 错误信息: {e}",
            e="fixture",
        )

    # Locals and varargs are outside the native lookup contract.
    local = make_bot()
    absent = missing()
    varargs = args_only(local, other=local)
    left, right = await asyncio.gather(handler(local), handler(make_bot("other")))
    assert absent and absent == varargs
    assert (
        left
        == right
        == {
            "self": True,
            "nearest": True,
            "keyword_only": True,
            "detached": absent,
            "thread": absent,
        }
    )
    return {
        "no_bot": absent,
        "varargs": varargs,
        "tasks": [left, right],
        "translation": await error_translation(local),
    }


async def observe_profile_writes(model, actor, phase, *, member="profile-reader", write=None):
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    write = write or partial(actor, writable=True)
    args = ("astrbot", member, "room")
    writes = []

    def record(conn, cursor, statement, parameters, context, executemany):
        words = statement.upper().split()
        if words[:3] == ["INSERT", "INTO", "COREUSER"] or words[:2] == ["UPDATE", "COREUSER"]:
            writes.append(words[0])

    event.listen(Engine, "before_cursor_execute", record)
    try:
        if phase == 1:
            with write(member):
                assert await model.insert_user(*args, "First", None) == 1
                assert await model.insert_user(*args, "Second", "icon") == 1
                # Enter the write-side check with the row already updated, just
                # as when a second writer wins between the two lookups.
                assert await model._insert_user_if_changed(*args, "Second", "icon") == 1
            assert writes == ["INSERT", "UPDATE"], writes
            async def concurrent_delivery():
                with write(member):
                    return await model.insert_user(args[0], member, "parallel", "Second", "icon")

            assert await asyncio.gather(concurrent_delivery(), concurrent_delivery()) == [1, 1]
            assert writes == ["INSERT", "UPDATE", "INSERT"], writes
        with actor(member):
            assert await model.insert_user(*args, "Second", "icon") == 1
            rows = await model.select_rows(user_id=member, bot_id=args[0])
            observed = sorted((row.group_id, row.user_name, row.user_icon) for row in rows)
            assert observed == [("parallel", "Second", "icon"), ("room", "Second", "icon")]
        assert writes == (["INSERT", "UPDATE", "INSERT"] if phase == 1 else [])
        return {"writes": writes, "stored": observed}
    finally:
        event.remove(Engine, "before_cursor_execute", record)


async def check(mode, phase, worker):
    sys.addaudithook(offline)
    native = mode == "native"
    work = Path.cwd()
    admin = nullcontext
    if native:
        sys.path.insert(0, str(work))
        from gsuid_core.utils.database import base_models as db

        await db.init_database()
        from gsuid_core.utils.database.startup import create_core_tables

        await create_core_tables()
    else:
        sys.path.insert(0, str(worker))
        from sayu_compat import install
        from plugin_runtime import PluginRuntime
        from service_settings import management_scope

        data = work / "private"
        install("lang_probe", "", data, source_root=work)
        runtime = PluginRuntime(data)
        runtime.install(work, "lang_probe")
        admin = partial(management_scope, writable=True)
        with admin():
            async with runtime.orm.startup():
                await runtime.orm.migrate()

    from gsuid_core.bot import Bot
    from gsuid_core.config import core_config
    from gsuid_core.models import Event
    from gsuid_core.utils.database.models import CoreUser

    def actor(name="actor", adapter="astrbot", private=True, writable=False, *,
              preferences=False, account_records=False):
        if native:
            return nullcontext()
        from plugin_bindings import binding_scope

        return binding_scope(
            name, adapter, private, writable=writable,
            preferences=preferences, account_records=account_records,
        )

    def profile_delivery(name="actor"):
        # Same private owner capabilities as the real account route. No
        # unrestricted write grant, including for concurrent callbacks.
        return actor(name, preferences=True, account_records=True)

    def make_bot(name="actor", adapter="astrbot"):
        return Bot(None, Event(user_id=name, bot_id=adapter, user_type="direct"))

    report = {"profile": await observe_profile_writes(CoreUser, actor, phase)}
    report["private_profile"] = await observe_profile_writes(
        CoreUser, actor, phase, member="account-profile", write=profile_delivery
    )
    member = "group-name-reader"
    if phase == 1:
        with actor(member, writable=True):
            for group, name in ((None, "1"), ("", "   "), (" g ", " 1 "), ("g", " First "),
                                ("g", "Second"), ("1", "Last")):
                await CoreUser.full_insert_data(
                    user_id=member, bot_id="astrbot", group_id=group, user_name=name
                )
            await CoreUser.update_data_by_xx({"user_id": member, "group_id": ""}, user_name=None)
        with actor(member, adapter="second", writable=True):
            await CoreUser.insert_user("second", member, "other-group", "Other adapter", None)
        with actor("another-reader", writable=True):
            await CoreUser.insert_user("astrbot", "another-reader", "other-room", "Other user", None)
    with actor(member):
        groups = [
            await CoreUser.get_group_ids_for_user(member, "astrbot", cap)
            for cap in (-1, 0, 1, 2, 3, 4, 5, 50)
        ]
        assert groups == [[], [], [], [], ["g"], ["g", "1"], ["g", "1", "g"], ["g", "1", "g"]], groups
        assert await CoreUser.get_group_ids_for_user("") == []
        assert await CoreUser.get_names_by_ids([]) == {}
        names = await CoreUser.get_names_by_ids([member, member], "astrbot")
        assert names == {member: "First"}, names
        report["owner_group_name_queries"] = [groups, names]
        if not native:
            assert await CoreUser.get_group_ids_for_user(member) == groups[-1]
            assert await CoreUser.get_names_by_ids([member], "") == names
        else:
            assert "other-group" in await CoreUser.get_group_ids_for_user(member)
            assert await CoreUser.get_names_by_ids([member, "another-reader"], "astrbot") == {
                member: "First", "another-reader": "Other user"
            }
    with admin():
        core_config.set_config("LANGUAGE", "en")
    if phase == 1:
        with profile_delivery():
            report["empty"] = await CoreUser.get_user_lang("actor")
            report["update_missing"] = await CoreUser.set_user_lang(
                "actor", "astrbot", "ja"
            )
            report["still_empty"] = await CoreUser.get_user_lang("actor")
            report["rows"] = [
                await CoreUser.insert_user("astrbot", "actor", room, "Reader", "icon")
                for room in ("room1", "room2", "room1")
            ]
            bot = make_bot()
            report["old_bot"] = await bot.get_lang()
            report["set"] = await CoreUser.set_user_lang("actor", "astrbot", "ja")
            report["cached_bot"] = await bot.get_lang()
            fresh = make_bot()
            report["new_bot"] = await fresh.get_lang()
            report["translated"] = await fresh.t(
                "server.bot_connected", bot_id="sample"
            )
            report["call_bot"] = await observe_call_bot(make_bot)
            report["stored"] = [
                r.language
                for r in await CoreUser.select_rows(user_id="actor", bot_id="astrbot")
            ]
        with actor("other", writable=True):
            await CoreUser.insert_user("astrbot", "other", None, None, None)
            report["other_actor"] = await make_bot("other").get_lang()
        assert report["empty"] == report["still_empty"] == report["cached_bot"] == "en"
        assert report["new_bot"] == "ja" and report["stored"] == ["ja", "ja"]
    else:
        with profile_delivery():
            bot = make_bot()
            report["reopened"] = await bot.get_lang()
            report["update_invalid"] = await CoreUser.set_user_lang(
                "actor", "astrbot", "unavailable"
            )
            report["saved_invalid"] = (
                await CoreUser.base_select_data(user_id="actor", bot_id="astrbot")
            ).language
            report["global_for_invalid"] = await make_bot().get_lang()
            report["cleared"] = await CoreUser.set_user_lang("actor", "astrbot", None)
            report["global_for_clear"] = await make_bot().get_lang()
        assert report["reopened"] == "ja" and report["saved_invalid"] == "unavailable"
        assert report["global_for_invalid"] == report["global_for_clear"] == "en"
    result = {"shared": report}
    if native:
        await db.engine.dispose()
    elif phase == 1:
        from port_errors import Unsupported

        denied = []

        async def reject(name, awaitable):
            try:
                await awaitable
            except Unsupported:
                denied.append(name)
            else:
                raise AssertionError(f"missing rejection for {name}")

        with actor():
            assert await CoreUser.get_user_lang("actor") == "ja"
            await reject("readonly_profile", CoreUser.insert_user("astrbot", "actor", "room1", "changed", None))
            await reject(
                "readonly", CoreUser.set_user_lang("actor", "astrbot", "zh-cn")
            )
            await reject("other_user", CoreUser.get_user_lang("other"))
            await reject("other_adapter", CoreUser.get_user_lang("actor", "elsewhere"))
            await reject("task", asyncio.create_task(make_bot().get_lang()))
        with profile_delivery():
            await reject("foreign_profile", CoreUser.insert_user("astrbot", "other", None, "Other", None))
            await reject("foreign_adapter", CoreUser.insert_user("other", "actor", None, "Other", None))
            await reject("foreign_language", CoreUser.set_user_lang("other", "astrbot", "ja"))
            await reject("detached_update", asyncio.create_task(CoreUser.set_user_lang("actor", "astrbot", "en")))
            await reject("directory", CoreUser.get_all_user())
            await reject("raw_profile_update", CoreUser.update_data_by_xx(
                {"user_id": "actor"}, user_name="not allowed"
            ))
            await reject("raw_profile_insert", CoreUser.full_insert_data(
                user_id="actor", bot_id="astrbot", group_id="raw"
            ))
            assert await CoreUser.get_user_lang("actor") == "ja"
            assert await CoreUser.get_names_by_ids(["actor"]) == {"actor": "Reader"}
        with actor(preferences=True):
            await reject("preference_only_insert", CoreUser.insert_user(
                "astrbot", "actor", "room3", "Reader", None
            ))
            assert await CoreUser.set_user_lang("actor", "astrbot", "ja") == 0
        with actor(account_records=True):
            await reject("account_only_language", CoreUser.set_user_lang("actor", "astrbot", "en"))
        with actor(private=False):
            await reject("public_pref", CoreUser.get_user_lang("actor"))
            assert await fresh.get_lang() == "en"
        with actor(member):
            await reject("mixed_name_batch", CoreUser.get_names_by_ids([member, "another-reader"]))
            await reject("mixed_name_batch_reversed", CoreUser.get_names_by_ids(["another-reader", member]))
            await reject("foreign_groups", CoreUser.get_group_ids_for_user("another-reader"))
            await reject("wrong_groups_adapter", CoreUser.get_group_ids_for_user(member, "second"))
            await reject("wrong_names_adapter", CoreUser.get_names_by_ids([member], "second"))
            await reject("detached_names", asyncio.create_task(CoreUser.get_names_by_ids([member])))
        with actor(member, private=False):
            await reject("public_groups", CoreUser.get_group_ids_for_user(member))
            assert await CoreUser.get_group_ids_for_user(member, cap=0) == []
        with actor("actor", adapter="other"):
            assert await make_bot("actor", "other").get_lang() == "en"
        assert await fresh.get_lang() == "en"
        result["guard"] = denied
    return result


def main(*, exercise=check, script=__file__):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument(
        "--reference", type=Path, default=REFERENCE
    )
    parser.add_argument("--child", choices=("loader", "native"))
    parser.add_argument("--phase", type=int)
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.child:
        report = asyncio.run(exercise(args.child, args.phase, args.worker))
    else:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            sources = copy_reference(args.reference.resolve(), work / "native")
            (work / "loader").mkdir()
            worker = args.worker.resolve() if args.worker else work / "worker.pyz"
            if not args.worker:
                worker.write_bytes(
                    worker_archive(
                        json.loads((ROOT / "profiles/lock.json").read_bytes())["waves"]
                    )
                )
            report = {
                "reference": REFERENCE_COMMIT,
                "sources": sources,
                "worker_sha256": hashlib.sha256(worker.read_bytes()).hexdigest(),
            }
            for mode, exe in (
                ("native", sys.executable),
                ("loader", args.loader_python.resolve()),
            ):
                observations = []
                for phase in (1, 2):
                    output = work / f"{mode}-{phase}.json"
                    subprocess.run(
                        [
                            exe,
                            "-IB",
                            "-X",
                            "utf8",
                            script,
                            "--child",
                            mode,
                            "--worker",
                            str(worker),
                            "--phase",
                            str(phase),
                            "--output",
                            str(output),
                        ],
                        cwd=work / mode,
                        check=True,
                        timeout=60,
                    )
                    observations.append(json.loads(output.read_bytes()))
                report[mode] = observations
        assert [r["shared"] for r in report["native"]] == [
            r["shared"] for r in report["loader"]
        ]
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
