"""Compare the native CoreUser directory in two isolated database generations."""

import ast
import asyncio
from hashlib import sha256
from pathlib import Path
import sys
from typing import Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))
from native_contract import offline
from user_language_contract import main


async def update_group_counts(users, groups):
    # Use the original management callback without starting unrelated cron jobs.
    path = Path.cwd().parent / "native/gsuid_core/buildin_plugins/core_command/core_status/__init__.py"
    raw = path.read_bytes()
    assert sha256(raw).hexdigest() == "1e411a1108b5c8ab5f98d082072c89b5eca00ee35e5f9f8e724c6cbe17b44874"
    functions = [
        node for node in ast.parse(raw).body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "count_group_user"
    ]
    assert len(functions) == 1 and not functions[0].decorator_list
    scope = dict(CoreUser=users, CoreGroup=groups, Sequence=Sequence)
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), "exec"), scope)
    await scope["count_group_user"]()


async def directory(phase):
    from gsuid_core.utils.database.models import CoreGroup, CoreUser

    if phase == 1:
        assert await CoreUser.get_all_user() == []
        assert await CoreUser.get_distinct_user_count() == 0
        for group in ("blue", "red", "empty"):
            assert await CoreGroup.insert_group("local", group) == 1
        for adapter, user, group, name in (
            ("local", "reader", "blue", "First"),
            ("local", "reader", "red", "Second"),
            ("local", "writer", "blue", "Writer"),
            ("remote", "reader", "blue", "Third"),
            ("local", "solo", None, None),
        ):
            assert await CoreUser.insert_user(adapter, user, group, name, None) == 1
        assert await CoreUser.set_user_lang("reader", "local", "ja") == 0
        assert await CoreUser.clean_repeat_user() == 0
        await update_group_counts(CoreUser, CoreGroup)
    rows = await CoreUser.get_all_user()
    assert all(isinstance(r, CoreUser) for r in rows)
    assert len(rows) == 5 and [r.id for r in rows] == [r.id for r in await CoreUser.get_all_data()]
    ids = sorted(await CoreUser.get_all_user_list())
    assert ids == ["reader", "solo", "writer"] and await CoreUser.get_distinct_user_count() == 3
    names = await CoreUser.get_names_by_ids(ids)
    assert names == {"reader": "First", "writer": "Writer"}
    assert await CoreUser.get_names_by_ids(ids, "remote") == {"reader": "Third"}
    assert await CoreUser.get_user_lang("reader", "local") == "ja"
    memberships = await CoreUser.get_group_ids_for_user("reader")
    assert sorted(memberships) == ["blue", "red"]
    counts = {}
    for group, expected in (("blue", 3), ("red", 1), ("empty", 0), (None, 1)):
        members = await CoreUser.get_group_all_user(group)
        assert len(members) == await CoreUser.get_group_all_user_count(group) == expected
        assert all(r.group_id == group and isinstance(r, CoreUser) for r in members)
        counts[str(group)] = [r.id for r in members]
    saved = {g.group_id: g.group_count for g in await CoreGroup.get_all_group()}
    assert saved == {"blue": 3, "red": 1, "empty": 0}
    result = dict(
        users=[r.model_dump() for r in rows], distinct=ids, names=names,
        memberships=memberships, groups=counts, stored_counts=saved,
    )
    if phase == 2:
        # The pinned query does not select id. Preserve the native failure
        # when a duplicate actually requires deletion and compare persisted rows.
        await CoreUser.full_insert_data(
            user_id="reader", bot_id="local", group_id="blue", user_name="Duplicate"
        )
        try:
            await CoreUser.clean_repeat_user()
        except AttributeError as exc:
            result["cleanup_error"] = [type(exc).__name__, str(exc)]
        else:
            raise AssertionError("duplicate did not reach the native cleanup error")
        assert len(await CoreUser.get_all_user()) == 6
    return result


async def check(mode, phase, worker):
    sys.addaudithook(offline)
    work = Path.cwd()
    if mode == "native":
        sys.path.insert(0, str(work))
        from gsuid_core.utils.database import base_models as db

        await db.init_database()
        from gsuid_core.utils.database.startup import create_core_tables

        try:
            await create_core_tables()
            return {"shared": await directory(phase)}
        finally:
            await db.engine.dispose()

    sys.path.insert(0, str(worker))
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from sayu_compat import install
    from service_settings import management_scope

    denied = []

    async def rejected(call):
        from port_errors import Unsupported

        try:
            await call
        except Unsupported:
            denied.append(type(call).__name__)
            return
        raise AssertionError("directory operation escaped its lifecycle grant")

    data = work / "profile"
    install("directory_probe", "", data, source_root=work)
    runtime = PluginRuntime(data)
    runtime.install(work, "directory_probe")
    from gsuid_core.utils.database.models import CoreUser

    with management_scope(writable=True):
        async with runtime.orm.startup():
            await runtime.orm.migrate()
            result = await directory(phase)
            await rejected(asyncio.create_task(CoreUser.get_all_user()))
            await rejected(asyncio.create_task(CoreUser.get_names_by_ids(["reader"])))
        await rejected(CoreUser.get_all_user_list())

    for private, writable in ((False, False), (True, False), (True, True)):
        with binding_scope("reader", "local", private, writable=writable):
            await rejected(CoreUser.get_all_data())
            await rejected(CoreUser.get_all_user())
            await rejected(CoreUser.get_all_user_list())
            await rejected(CoreUser.get_distinct_user_count())
            await rejected(CoreUser.get_group_all_user("blue"))
            await rejected(CoreUser.get_group_all_user_count("blue"))
            await rejected(CoreUser.clean_repeat_user())
            if private:
                assert await CoreUser.get_names_by_ids(["reader"]) == {}
                assert await CoreUser.get_group_ids_for_user("reader") == []
    assert len(denied) == 24
    return {"shared": result, "denied": len(denied)}


if __name__ == "__main__":
    main(exercise=check, script=__file__)
