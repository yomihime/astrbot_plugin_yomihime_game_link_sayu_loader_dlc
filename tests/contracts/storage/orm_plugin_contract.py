"""Compare custom plugin models with the pinned model methods on private SQLite."""

import argparse
import ast
import asyncio
from contextlib import chdir
from functools import wraps
from hashlib import sha256
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.reference import REFERENCE  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402

PLUGIN = "OwnerProbe"
SOURCE = Path(__file__).resolve().parents[3] / "tests/orm_fixture" / PLUGIN / "__init__.py"
PATH = "gsuid_core.utils.database."


def declarations(name, digest):
    raw = (REFERENCE / "gsuid_core/utils/database" / (name + ".py")).read_bytes()
    if sha256(raw).hexdigest() != digest:
        raise ValueError("database reference changed")
    return ast.parse(raw).body


async def oracle():
    """Run only upstream model declarations and methods. Supply isolated sessions."""
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import registry
    from sqlmodel import SQLModel

    class LocalModel(SQLModel, registry=registry()):
        pass

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    active = None

    def session(func):
        @wraps(func)
        async def call(cls, *args, **kwargs):
            nonlocal active
            if active is not None:
                return await func(cls, active, *args, **kwargs)
            async with AsyncSession(engine, expire_on_commit=False) as db, db.begin():
                active = db
                try:
                    return await func(cls, db, *args, **kwargs)
                finally:
                    active = None

        return call

    base = ModuleType(PATH + "base_models")
    models = ModuleType(PATH + "models")
    plugin = ModuleType("oracle")
    ns = vars(base)
    ns.update(with_session=session, with_read_session=session, DatabaseBind=SimpleNamespace,
              core_db=SimpleNamespace(db_type="sqlite"), logger=SimpleNamespace(trace=lambda *a: None),
              i18n_t=lambda *a, **kw: "", _UPSERT_CHUNK=400)
    nodes = declarations("base_models", "91bf12e21616c91395ec7394e01c3f095dbc845e09b7972476d2f33c0ca018f8")
    with patch.dict(sys.modules, {base.__name__: base, models.__name__: models, plugin.__name__: plugin}):
        imports = [node for node in nodes if isinstance(node, ast.ImportFrom)
                   and node.module.split(".")[0] in {"typing", "sqlmodel", "sqlalchemy"}]
        exec(compile(ast.Module(imports, []), "base_models.py", "exec"), ns)
        ns["SQLModel"] = LocalModel
        body = [node for node in nodes if (
            isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
            and getattr(node.value.func, "id", "") == "TypeVar"
        ) or getattr(node, "name", "") in {"_mapped_column", "BaseIDModel", "BaseBotIDModel", "BaseModel", "Bind", "User"}]
        exec(compile(ast.Module(body, []), "base_models.py", "exec"), ns)
        nodes = declarations("models", "4cbcd3da0c1f5d97e2647f3a47aa364d83b9e6711ad33c48fe79158e91a5bf11")
        imports = [node for node in nodes if isinstance(node, ast.ImportFrom)
                   and node.module.split(".")[0] in {"sqlmodel", "sqlalchemy", "base_models"}]
        exec(compile(ast.Module(imports, []), "models.py", "exec"), vars(models))
        exec(compile(SOURCE.read_bytes(), str(SOURCE), "exec"), vars(plugin))
        try:
            async with engine.begin() as conn:
                await conn.run_sync(LocalModel.metadata.create_all)
            return await plugin.exercise()
        finally:
            await engine.dispose()


async def run(worker, work):
    sys.addaudithook(offline)
    sys.path.insert(0, str(worker))
    import sayu_compat
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from service_settings import management_scope

    async def denied(awaitable):
        try:
            await awaitable
        except Unsupported:
            return
        raise AssertionError("expected an owner or generation denial")

    path = work / "plugins" / PLUGIN / "__init__.py"
    path.parent.mkdir(parents=True)
    path.write_bytes(SOURCE.read_bytes())
    data = work / "data"
    sayu_compat.install(PLUGIN, "probe", data, source_root=work / "plugins", runtime_mode="package")
    runtime = PluginRuntime(data)
    with management_scope(writable=True):
        await runtime.start(work / "plugins", PLUGIN)
    try:
        plugin = sys.modules[next(iter(runtime.modules))]
        from gsuid_core.utils.database import base_models as base

        async def identify(cls, session):
            return isinstance(session, base.AsyncSession)

        calls = [decorator(func=identify) for decorator in (
            base.with_session, base.with_read_session, base.with_session_budget(1.0),
        )]
        expected = await oracle()
        assert expected[2] == [("a", 7), ("b", 5)] and expected[4] == ["202", "101"]
        row = plugin.Bookmark
        with binding_scope("owner", "adapter", True, writable=True):
            for call in calls:
                assert await call(row)
            assert await plugin.exercise() == expected
            await denied(row.update_data_by_data({"topic": "a"}, {"user_id": "other"}))
            await denied(row.update_data_by_xx({"bot_id": "other"}, score=8))
            await denied(row.batch_insert_data_with_update(
                [row(user_id="other", bot_id="adapter", topic="c", score=9)],
                ["score"], ["bot_id", "user_id", "topic"],
            ))
            assert await row.scores() == expected[2]
        with binding_scope("owner", "adapter", True):
            assert await row.scores() == expected[2]
            await denied(plugin.Profile.get_all_user())
            await denied(row.award("owner", "adapter"))
        with binding_scope("owner", "adapter", True, uid_write=True):
            assert await plugin.Roster.switch_uid_by_game("owner", "adapter") == 0
            assert await plugin.Roster.get_uid_by_game("owner", "adapter") == "101"
        for user, adapter in (("owner", "second"), ("second", "adapter")):
            with binding_scope(user, adapter, True, account_records=True):
                assert await row.scores() == []
                assert await plugin.Profile.get_all_user() == []
                assert await plugin.Roster.get_uid_by_game(user, adapter) is None
                await denied(row.select_data("owner", "adapter"))
    finally:
        await runtime.stop()
    # Reinstall the API and open the same profile with a new owner lease.
    # Old custom decorators and inherited CRUD methods must both retire.
    sayu_compat.install(PLUGIN, "probe", data, source_root=work / "plugins", runtime_mode="package")
    runtime = PluginRuntime(data)
    try:
        with management_scope(writable=True):
            await runtime.start(work / "plugins", PLUGIN)
        current = sys.modules[next(iter(runtime.modules))]
        assert current is not plugin and current.Bookmark is not row
        with binding_scope("owner", "adapter", True, writable=True):
            assert await current.Bookmark.scores() == expected[2]
            assert await current.Roster.get_uid_by_game("owner", "adapter") == "101"
            for call in calls:
                await denied(call(None))
            await denied(row.scores())
            await denied(row.select_rows())
        print("Matched custom models and verified owner, adapter, credential and generation isolation")
    finally:
        await runtime.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", required=True, type=Path)
    parser.add_argument("--work", required=True, type=Path)
    args = parser.parse_args()
    worker = args.worker.resolve()
    args.work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.work.resolve()) as folder, chdir(folder):
        asyncio.run(run(worker, Path(folder)))
