"""Private memory repair, with a scoped SQLite snapshot before the first change."""

from pathlib import Path
from tempfile import NamedTemporaryFile

from plugin_ai.bulk import available, check_mentions, check_preferences, preflight as check_bulk, snapshot
from plugin_ai.files import PrivateFolder
from plugin_ai.identity import identity_session as identity_session, private_users
from plugin_ai.memory_writes import entity_targets as entity_targets
from plugin_ai.planning import partition_name
from plugin_ai.store import owner
from port_errors import Unsupported


def marker_scope(scope):
    # One actor's database can contain multiple independent group conversations.
    # Completing a private migration must not suppress work in a different group.
    return scope + ":" + partition_name()


async def roster(*, include_profile=False):
    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.utils.database.models import CoreUser

    owner(write=True)
    columns = ((CoreUser.user_id, CoreUser.group_id, CoreUser.user_name, CoreUser.user_icon)
               if include_profile else (CoreUser.group_id, CoreUser.user_id))
    async with async_maker() as session:
        return (await session.execute(private_users(*columns))).all()


def _file(requested, default):
    from gsuid_core.data_store import AI_CORE_PATH

    folder = PrivateFolder(AI_CORE_PATH, Path("memory_repairs") / partition_name(), owner(write=True))
    path = folder.checked(folder.path / default if requested is None else requested)
    if (path.parent != folder.path or not path.name.endswith(Path(default).suffix)
            or path.exists() and not path.is_file()):
        raise Unsupported("memory migration output must stay in its private directory")
    return path


def audit_path(requested):
    return _file(requested, "repair_audit_v2_1.jsonl")


def backup_path(requested):
    return _file(requested, "GsData_pre_v2_1.db.bak")


def table_names():
    from gsuid_core.ai_core.memory.database.bulk_ops import TABLE_NAMES

    return frozenset(TABLE_NAMES)


async def _check_speakers(session, keys, spawn):
    from sqlalchemy import select
    from gsuid_core.ai_core.memory.database import AIMemEntity, AIMemEpisode
    from gsuid_core.ai_core.memory.identity import is_human_speaker_id

    actor = owner(write=True).actor
    stmt = select(AIMemEntity.user_id, AIMemEntity.is_speaker).where(AIMemEntity.scope_key.in_(keys))
    for uid, speaker in await session.execute(stmt):
        if uid and uid != actor:
            raise Unsupported("migration cannot change another speaker's identity")
        if spawn and speaker:
            raise Unsupported("speaker repair requires explicit foreground-only migration")
    stmt = select(AIMemEpisode.speaker_ids).where(AIMemEpisode.scope_key.in_(keys))
    async for speakers in await session.stream_scalars(stmt):
        for uid in speakers or ():
            if is_human_speaker_id(str(uid)):
                if str(uid).strip() != actor:
                    raise Unsupported("cannot recreate speakers from another account")
                if spawn:
                    raise Unsupported("speaker backfill requires explicit foreground-only migration")


async def preflight(spawn):
    keys = available()
    await check_bulk(keys, True)
    async with snapshot() as session:
        await _check_speakers(session, keys, spawn)


async def backup(session, path, spawn):
    """Export only the authorized rows through the existing writer and SQLite authorizer."""
    from sqlalchemy import create_engine, select
    from sqlalchemy.engine import URL
    from gsuid_core.ai_core.memory.database import AIMemEpisode, mem_episode_entity_mentions as links
    from gsuid_core.ai_core.memory.database.bulk_ops import MEMORY_MODELS
    from plugin_ai.lexical import _check

    _check(session, write=True)
    keys = available()
    await _check_speakers(session, keys, spawn)
    await check_preferences(session, keys)
    await check_mentions(session, keys=keys)
    path = backup_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temp = Path(tmp.name)
    try:
        engine = create_engine(URL.create("sqlite", database=str(temp)))
        try:
            with engine.begin() as target:
                for model in MEMORY_MODELS:
                    table = model.__table__
                    table.create(target)
                    stmt = select(table).where(table.c.scope_key.in_(keys))
                    async for batch in (await session.stream(stmt)).mappings().partitions(500):
                        target.execute(table.insert(), [dict(row) for row in batch])
                links.create(target)
                stmt = select(links).join(AIMemEpisode, links.c.episode_id == AIMemEpisode.id).where(
                    AIMemEpisode.scope_key.in_(keys)
                )
                async for batch in (await session.stream(stmt)).mappings().partitions(500):
                    target.execute(links.insert(), [dict(row) for row in batch])
        finally:
            engine.dispose()
        _check(session, write=True)
        # Preserve the original pre-repair image when retrying an interrupted migration.
        if not backup_path(path).exists():
            temp.replace(path)
        return str(path)
    finally:
        temp.unlink(missing_ok=True)
