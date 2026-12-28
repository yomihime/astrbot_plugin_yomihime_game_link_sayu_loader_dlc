"""Offline runtime and SQLite fixtures. Import worker modules only after selecting a side."""

import sys
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from unittest.mock import patch

from contracts.support.runtime_fixture import installed_runtime, select_side as activate


def select_side(side, worker):
    activate(side, worker)
    return side == "native"


def installed(name="fixture", *, source=None, package=False):
    root = Path.cwd()
    options = {"source_root": source} if source else {}
    if package:
        options["runtime_mode"] = "package"
    return installed_runtime(source or root, name, root / "data", **options)


@asynccontextmanager
async def plugin_probe(side, worker, name):
    if select_side(side, worker):
        yield None
        return
    source = Path.cwd() / "plugins"
    (source / name).mkdir(parents=True)
    (source / name / "__init__.py").touch()
    async with installed(name, source=source) as runtime:
        yield runtime


@asynccontextmanager
async def managed_database(runtime):
    from service_settings import management_scope

    with management_scope(writable=True):
        async with runtime.orm.startup():
            await runtime.orm.migrate()
        yield


async def migrate(runtime):
    async with managed_database(runtime):
        pass


async def create_tables(engine, *models, extra_tables=(), checkfirst=True):
    async with engine.begin() as conn:
        for model in models:
            await conn.run_sync(model.__table__.create, checkfirst=checkfirst)
        for table in extra_tables:
            await conn.run_sync(table.create, checkfirst=checkfirst)


@asynccontextmanager
async def native_database():
    from gsuid_core.utils.database import base_models as db

    assert db._db_type == "sqlite" and Path(db.db_url).resolve().is_relative_to(Path.cwd())
    await db.init_database()
    try:
        yield db
    finally:
        await db.engine.dispose()


@asynccontextmanager
async def in_memory(*models, checkfirst=True):
    from gsuid_core.utils.database import base_models as db
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        with (db.core_db.override_for_test(engine), patch.object(db, "engine", engine),
              patch.object(db, "async_maker", maker)):
            if models:
                await create_tables(engine, *models, checkfirst=checkfirst)
            yield maker
    finally:
        await engine.dispose()


@asynccontextmanager
async def memory_database(side, worker, *, mentions=True, episode_only=False, extra_models=None, manage=False):
    """Open just the tables the native scenario uses, or the corresponding private ORM."""
    if select_side(side, worker):
        async with native_database() as db:
            if episode_only:
                from gsuid_core.ai_core.memory.database import AIMemEpisode

                models = (AIMemEpisode,)
            else:
                from gsuid_core.ai_core.memory.database import bulk_ops

                models = bulk_ops.MEMORY_MODELS
            tables = ()
            if mentions:
                from gsuid_core.ai_core.memory.database import mem_episode_entity_mentions

                tables = (mem_episode_entity_mentions,)
            extra = extra_models() if extra_models else ()
            await create_tables(db.engine, *models, *extra, extra_tables=tables)
            yield db.async_maker, None
        return

    from plugin_ai.identity import identity_session

    def maker():
        return identity_session(write=True)

    async with installed(source=Path.cwd()) as runtime:
        if manage:
            async with managed_database(runtime):
                yield maker, runtime
        else:
            await migrate(runtime)
            yield maker, runtime


def memory_scope(runtime, actor="101", adapter="a", *, write=False):
    if runtime is None:
        return nullcontext()
    from plugin_bindings import binding_scope

    flags = dict(writable=True) if write else dict(preferences=True)
    return binding_scope(actor, adapter, True, **flags)


def counting_provider():
    """Deterministic, three-dimensional vectors without an external model."""
    from gsuid_core.ai_core.rag.embedding.base import EmbeddingProvider

    class Count(EmbeddingProvider):
        @property
        def dimension(self):
            return 3

        @property
        def max_input_tokens(self):
            return 8192

        def embed_sync(self, texts):
            return [[float(text.count(c)) for c in "甲乙丙"] for text in texts]

    return Count()


@asynccontextmanager
async def vector_index(*, name="count", plugin="fixture", with_model=False):
    from gsuid_core.ai_core.rag import base
    from gsuid_core.ai_core.rag.embedding_registry import (
        EmbeddingProviderEntry,
        register_embedding_provider,
    )
    from gsuid_core.ai_core.rag.qlocal import LocalQdrant

    provider = counting_provider()
    register_embedding_provider(EmbeddingProviderEntry(name, type(provider), plugin=plugin))
    with patch.object(base, "embedding_provider", provider):
        model = (patch.object(base, "embedding_model", base._EmbeddingModelWrapper(provider))
                 if with_model else nullcontext())
        with model, patch.object(base, "client", LocalQdrant(Path(":memory:"))) as client:
            try:
                yield client
            finally:
                await client.close()


def assert_observations(native, actual):
    if native is not None:
        for key, expected in native.items():
            assert actual[key] == expected, key


def oracle_module(name, prefix="gsuid_core.ai_core."):
    from types import ModuleType

    module = ModuleType(prefix + name)
    module.__package__ = module.__name__.rpartition(".")[0]
    sys.modules[module.__name__] = module
    return module, name.replace(".", "/") + ".py"


def journal_reference(name):
    from sayu_build.ai import package as assets
    from sayu_build.ai.journal import source

    if name not in assets.DIGESTS:
        return source(name)
    return assets.verified_source(assets.REFERENCE, "gsuid_core/ai_core/" + name, assets.DIGESTS[name])


@asynccontextmanager
async def oracle_database(*, explicit_commit=False):
    """Scope the native model registry, SQL sessions and partial imports to one observation."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.orm import registry

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    tables = registry()

    def transaction(fn):
        async def wrapped(cls, *args, **kwargs):
            async with maker() if explicit_commit else maker.begin() as session:
                result = await fn(cls, session, *args, **kwargs)
                if explicit_commit:
                    await session.commit()
                return result
        return wrapped

    try:
        with patch.dict(sys.modules):
            yield engine, maker, tables, transaction
    finally:
        await engine.dispose()
        tables.dispose()


def bind_memory_model(module, tree, model):
    import ast

    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "sqlmodel":
            node.names = [name for name in node.names if name.name != "SQLModel"]
    module.SQLModel = model


def compile_oracle(module, tree, path, *, tools=False):
    """Run native tool bodies without registering them as live tools."""
    import ast

    if tools:
        for node in tree.body:
            if isinstance(node, ast.AsyncFunctionDef):
                node.decorator_list.clear()
    exec(compile(tree, path, "exec"), vars(module))
    return module
