"""Exercise private MCP binding, revocation and masking in separate offline processes."""

import asyncio
import json
import sys
import weakref
from contextlib import contextmanager
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from contracts.support.native_contract import offline

USER, OTHER, BOT = "owner-1", "owner-2", "probe"
FIRST = {"SAMPLE": "临时测试值-one", "SHORT": "ab"}
SECOND = {"SAMPLE": "临时测试值-two"}


async def save(model, name, values, *, actor=USER, at=100.0, via="chat"):
    return await model.upsert_row(config_id=name, bot_id=BOT, user_id=actor, creds=values,
                                  bound_via=via, bound_at=at, last_ok_at=at + 2)


def describe(module, row):
    return [row.config_id, row.bot_id, row.user_id, row.group_id, row.status, row.bound_via,
            row.bound_at, row.last_ok_at, module.masked_summary(row)]


async def metadata(c):
    from gsuid_core.utils.database.base_models import Bind

    model = c.MCPUserCredential
    assert issubclass(model, Bind)
    await model.ensure_table()
    assert await c.resolve_user_creds("new", BOT, USER) == (None, None)
    assert await model.list_rows_for_config("new") == []
    assert not await model.delete_row("new", BOT, USER)
    assert await model.mark_expired("new", BOT, USER) is None
    row = model(config_id="new", bot_id=BOT, user_id=USER, group_id=None)
    assert c.get_creds(row) is None
    config = c.MCPConfig(name="new", user_env_keys=["SAMPLE"], env={"SAMPLE": "shared-test"},
                         headers={"fixture": "{SAMPLE}"}, args=["shared-test"])
    rendered = c.render_client_kwargs(config, FIRST)
    assert rendered["env"]["SAMPLE"] == FIRST["SAMPLE"]
    assert rendered["headers"]["fixture"] == FIRST["SAMPLE"]
    assert rendered["args"] == [FIRST["SAMPLE"]]
    assert config.env["SAMPLE"] == "shared-test"
    return {"schema": [model.__tablename__, list(model.model_fields), c.__all__],
            "empty": describe(c, row), "cleaned": list(c.sanitize_creds({" x ": " a ", " ": "invalid", "b": ""}))}


def configure_services(c):
    from gsuid_core.ai_core.mcp import bind_command as binding

    for cid, display in (("first", "Local"), ("second", "Local Notes")):
        config = c.MCPConfig(name=display, user_env_keys=["SAMPLE"], bind_alias=[display.lower()],
                             url="https://service.invalid/mcp", transport="streamable_http")
        ok, _ = binding.mcp_config_manager.create_config(cid, config)
        assert ok


async def commands(c):
    from gsuid_core.ai_core.evidence.providers import (
        get_state_provider,
        register_private_mcp_service,
    )
    from gsuid_core.ai_core.mcp import bind_command as binding
    from gsuid_core.ai_core.mcp.client import ensure_checkout_for_config
    from gsuid_core.bot import Bot
    from gsuid_core.models import Event

    replies = []

    class Transport:
        async def target_send(self, message, kind, recipient, *args, **kwargs):
            assert recipient == (USER if kind == "direct" else "room")
            assert all(value not in message for value in (FIRST["SAMPLE"], SECOND["SAMPLE"]))
            replies.append(message)

    async def invoke(handler, text="", *, group=False):
        event = Event(user_id=USER, bot_id=BOT, real_bot_id=BOT, bot_self_id="fixture", text=text,
                      group_id="room" if group else None, user_type="group" if group else "direct")
        before = len(replies)
        await handler(Bot(Transport(), event), event)
        assert len(replies) == before + 1
        return replies[-1]

    cfg = binding.mcp_config_manager.get_config("second")
    assert await ensure_checkout_for_config(cfg) == ""
    register_private_mcp_service("second")
    provider = get_state_provider("second")
    assert (await provider.current("second", BOT, USER)).value == "unbound"
    assert "Local Notes" in await invoke(binding.mcp_bind_cmd)
    guide = binding.bind_guide_for_tool("second", f"用户ID:{USER}")
    assert guide == await invoke(binding.mcp_bind_cmd, "local notes")
    assert guide == await invoke(binding.mcp_bind_cmd, "Local Notes a b")
    await invoke(binding.mcp_bind_cmd, "Local Notes", group=True)
    # No backend is enabled. The native gate rejects verification and no
    # binding is persisted until a real record is written through the API.
    await invoke(binding.mcp_bind_cmd, "Local Notes synthetic")
    assert await c.MCPUserCredential.get_row("second", BOT, USER) is None
    await save(c.MCPUserCredential, "second", SECOND)
    assert (await provider.current("second", BOT, USER)).value == "bound"
    assert "****-two" in await invoke(binding.mcp_bind_list_cmd)
    await invoke(binding.mcp_unbind_cmd, "local notes", group=True)
    assert (await provider.current("second", BOT, USER)).value == "bound"
    await invoke(binding.mcp_unbind_cmd, "local notes")
    assert (await provider.current("second", BOT, USER)).value == "unbound"
    await invoke(binding.mcp_bind_list_cmd)
    return replies


async def bindings(c, cipher):
    model = c.MCPUserCredential
    assert c._decrypt("not-a-credential") is None
    assert c._decrypt(c._encrypt(["not a map"])) is None
    assert c._decrypt(c._encrypt({"item": 42})) == {"item": "42"}
    broken = model(bot_id=BOT, user_id=USER, group_id=None, creds_json="not-a-credential")
    assert c.masked_summary(broken) == {} and c.get_creds(broken) is None
    first = await save(model, "one", FIRST)
    assert first.id is not None and first.group_id is None
    assert json.loads(cipher.decrypt(first.creds_json.encode())) == FIRST
    assert c.get_creds(first) == FIRST
    assert c.masked_summary(first) == {"SAMPLE": "****-one", "SHORT": "****"}
    history = [describe(c, first)]
    await save(model, "other", SECOND)
    rows = await model.list_rows_for_user(bot_id=BOT, user_id=USER)
    assert sorted(row.config_id for row in rows) == ["one", "other"]
    assert len(await model.list_rows_for_config("one")) == 1
    values, selected = await c.resolve_user_creds("one", BOT, USER)
    assert values == FIRST and selected.id == first.id
    selected.status = "revoked"
    assert c.get_creds(selected) is None
    history.append(describe(c, selected))
    await model.mark_expired(config_id="one", bot_id=BOT, user_id=USER)
    values, expired = await c.resolve_user_creds("one", BOT, USER)
    assert values is None and expired.status == "expired"
    history.append(describe(c, expired))
    restored = await save(model, "one", SECOND, at=200, via="admin_install")
    assert restored.id == first.id and c.get_creds(restored) == SECOND and restored.status == "ok"
    history.append(describe(c, restored))
    try:
        await save(model, "one", {"bad": object()})
    except TypeError:
        pass
    else:
        raise AssertionError("non-JSON credential accepted")
    assert (await c.resolve_user_creds("one", BOT, USER))[0] == SECOND
    assert await model.delete_row("one", BOT, USER)
    assert not await model.delete_row("one", BOT, USER)
    assert await c.resolve_user_creds("one", BOT, USER) == (None, None)
    await save(model, "other", FIRST)
    assert await model.delete_rows_for_config("other") == 1
    assert await model.delete_rows_for_config("other") == 0
    assert await model.list_rows_for_user(BOT, USER) == []
    return {"history": history, "commands": await commands(c)}


async def native():
    from cryptography.fernet import Fernet
    from gsuid_core.ai_core.mcp import credential_store as c
    from gsuid_core.utils.database import base_models as db
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    # Only this isolated reference process sees the ephemeral registration
    # secret. No setting or key is written to the working tree.
    code = Fernet.generate_key().decode("ascii")
    try:
        configure_services(c)
        with (db.core_db.override_for_test(engine), patch.object(db, "engine", engine),
              patch.object(db, "async_maker", maker), patch.object(c.core_config, "get_config",
              side_effect=lambda key: code if key == "REGISTER_CODE" else None)):
            result = await metadata(c)
            result["bindings"] = await bindings(c, c._fernet())
            return result
    finally:
        await engine.dispose()


@contextmanager
def denied():
    from port_errors import Unsupported

    try:
        yield
    except Unsupported:
        return
    raise AssertionError("operation without a private MCP grant succeeded")


class Grants:
    def __init__(self):
        self.ciphers = {}
        self.enabled = True

    def __call__(self, adapter, actor, *, write):
        assert adapter == BOT and actor in (USER, OTHER)
        if self.enabled == "unavailable":
            raise RuntimeError("internal provider detail")
        return self.ciphers.get(actor) if self.enabled else None


async def boundaries(c, grants):
    from plugin_bindings import binding_scope

    model = c.MCPUserCredential
    with denied():
        c._fernet().retire()
    with denied():
        await model.list_rows_for_config("private")
    with binding_scope(USER, BOT, True, writable=True, account_records=True):
        with denied():
            await model.list_rows_for_config("private")
        with denied():
            c._encrypt(FIRST)
    with binding_scope(USER, BOT, False, writable=True, mcp_credentials=True):
        with denied():
            await model.list_rows_for_config("private")
    with binding_scope(USER, BOT, True, writable=True, subscription_target=object(), mcp_credentials=True):
        with denied():
            c._encrypt(FIRST)
    with binding_scope(USER, BOT, True, preferences=True, uid_write=True, mcp_credentials=True):
        row = await save(model, "private", FIRST)
        with denied():
            await model.list_rows_for_user(BOT, OTHER)
        with denied():
            await model.delete_row("private", "other-bot", USER)
        with denied():
            await save(model, "private", FIRST, actor=OTHER)
        with denied():
            await asyncio.create_task(model.get_row("private", BOT, USER))
        with denied():
            await model.ensure_table(object())
        with denied():
            await model.batch_insert_data([model(bot_id=BOT, user_id=USER, group_id=None, creds_json="plaintext")])
        with denied():
            await model.update_data_by_data({"id": row.id}, {"creds_json": "plaintext"})
        grants.enabled = False
        with denied():
            await c.resolve_user_creds("private", BOT, USER)
        with denied():
            await save(model, "private", SECOND)
        grants.enabled = "unavailable"
        with denied():
            c.masked_summary(row)
        grants.enabled = True
        grants.ciphers[OTHER], grants.ciphers[USER] = grants.ciphers[USER], grants.ciphers[OTHER]
        values, unreadable = await c.resolve_user_creds("private", BOT, USER)
        assert values is None and unreadable.id == row.id
        grants.ciphers[OTHER], grants.ciphers[USER] = grants.ciphers[USER], grants.ciphers[OTHER]
        assert (await c.resolve_user_creds("private", BOT, USER))[0] == FIRST
    with binding_scope(USER, BOT, True, mcp_credentials=True):
        assert (await c.resolve_user_creds("private", BOT, USER))[0] == FIRST
        with denied():
            await model.delete_rows_for_config("private")
        with denied():
            await model.mark_expired("private", BOT, USER)
        with denied():
            c._encrypt(SECOND)
    with binding_scope(OTHER, BOT, True, writable=True, mcp_credentials=True):
        assert await model.list_rows_for_config("private") == []
        assert c._decrypt(row.creds_json) is None
        with denied():
            c.get_creds(row)
        with denied():
            c.masked_summary(row)
        await save(model, "private", SECOND, actor=OTHER)
        assert await model.delete_rows_for_config("private") == 1
    with binding_scope(USER, BOT, True, mcp_credentials=True):
        assert (await c.resolve_user_creds("private", BOT, USER))[0] == FIRST


async def retire_during_write(runtime, c):
    """Suspend immediately after the real SELECT and retire before encryption."""
    from plugin_bindings import binding_scope

    started, release = asyncio.Event(), asyncio.Event()
    select_row = c._select_row

    async def pause(*args):
        item = await select_row(*args)
        started.set()
        await release.wait()
        return item

    async def attempt():
        with binding_scope(USER, BOT, True, writable=True, mcp_credentials=True):
            await save(c.MCPUserCredential, "late", SECOND)

    with patch.object(c, "_select_row", pause):
        pending = asyncio.create_task(attempt())
        try:
            async with asyncio.timeout(10):
                await started.wait()
                await runtime.stop()
        finally:
            release.set()
            with denied():
                await pending
    for path in runtime.orm.root.glob("ai-mcp-*.sqlite3"):
        data = path.read_bytes()
        assert all(v["SAMPLE"].encode() not in data for v in (FIRST, SECOND))


async def loader():
    import sayu_compat
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from service_settings import management_scope

    data, source = Path.cwd() / "data", Path.cwd() / "plugins"
    (source / "CredentialProbe").mkdir(parents=True)
    (source / "CredentialProbe/__init__.py").touch()
    grants = Grants()
    sdk = find_spec("cryptography") is not None
    if sdk:
        from cryptography.fernet import Fernet

        grants.ciphers = {actor: Fernet(Fernet.generate_key()) for actor in (USER, OTHER)}
    for provider in (grants, None):
        sayu_compat.install("CredentialProbe", "", data, source_root=source)
        callback = provider.__call__ if provider else None
        lease = weakref.ref(callback) if callback else None
        runtime = PluginRuntime(data, mcp_credentials=callback)
        runtime.install(source, "CredentialProbe")
        del callback
        from gsuid_core.ai_core.mcp import credential_store as c

        try:
            with management_scope(writable=True):
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
                if sdk and provider:
                    configure_services(c)
            with binding_scope(USER, BOT, True, writable=True, mcp_credentials=True):
                if provider is grants:
                    result = await metadata(c)
                if sdk and provider:
                    result["bindings"] = await bindings(c, grants.ciphers[USER])
                else:
                    with denied():
                        c._encrypt(FIRST)
                    with denied():
                        c._decrypt("not-a-credential")
                    with denied():
                        await save(c.MCPUserCredential, "blocked", FIRST)
                    assert await c.MCPUserCredential.get_row("blocked", BOT, USER) is None
                    if provider is grants:
                        result["bindings"] = "cryptography unavailable"
                    elif sdk:
                        assert await c.MCPUserCredential.get_row("late", BOT, USER) is None
                        with denied():
                            await c.resolve_user_creds("private", BOT, USER)
                        assert await c.MCPUserCredential.delete_row("private", BOT, USER)
            if sdk and provider:
                await boundaries(c, grants)
            if lease:
                assert lease() is not None
            if sdk and provider:
                await retire_during_write(runtime, c)
        finally:
            await runtime.stop()
        if lease:
            assert lease() is None
        with binding_scope(USER, BOT, True, writable=True, mcp_credentials=True):
            with denied():
                c._encrypt(FIRST)
            with denied():
                await c.MCPUserCredential.ensure_table()
    return result


OPTIONAL_DEPENDENCIES = {
    "bindings": ("cryptography", "cryptography unavailable"),
}


async def exercise(side, worker):
    sys.addaudithook(offline)

    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
        return await native()
    sys.path.insert(0, str(worker))
    return await loader()
