"""SQLite meme metadata, pack membership, image selection and persona library imports."""

import asyncio
from dataclasses import asdict
from datetime import datetime

from contracts.ai.ai_persona_contract import bundle, png
from contracts.ai.fixtures import in_memory, installed, managed_database, select_side
from contracts.support.worker_cases import denied, raises, refused


def probes(script="tests/contracts/ai/ai_meme_store_contract.py"):
    def methods(cls, names):
        return " ".join(f"{cls}.{name}" for name in names.split())

    return (
        ("ai_core.meme.pack_model", script, "AiMemePackItem AiMemePackMigration "
         "AiMemePackMigration.mark AiMemePackMigration.has_at_least PackStore " + methods("PackStore", """
            ensure_default_pack ensure_collected_pack mount_default_pack delete_binds_for_persona
            pack_ids_for_persona pack_ids_of_meme pack_ids_by_memes set_meme_packs get_pack get_by_name
            create_pack rename_pack ensure_named_pack list_summaries replace_binds add_bind_if_missing
            bind_count add_member remove_members delete_members_of_meme delete_members_of_memes
            member_meme_ids apply_successful_tag prepare_retag clear_pending_pack reject_meme
            note_pending_pack delete_pack
         """)),
        ("ai_core.meme.database_model", script, "AiMemeKnowledge AiMemeKnowledge.match_terms "
         "AiMemeKnowledge.upsert_term AiMemeKnowledge.bump_hit " + methods("AiMemeRecord", """
            get_by_meme_id exists_by_meme_id insert_record update_record batch_set_enabled delete_by_meme_id
            list_for_purge delete_by_meme_ids get_by_folder get_all_records get_by_meme_ids list_incomplete_records
            count_incomplete_records get_pending_records get_all_by_status get_all_by_folder get_all_records_no_page
            random_pick least_used_pick record_usage get_stats get_distinct_personas count_daily_by_group
            search_by_ids get_by_persona search_by_tags search_lexical_candidates confirm_sendable
            random_pick_in_packs least_used_pick_in_packs list_pack_members
         """)),
    )


def library_probes(script="tests/contracts/ai/ai_meme_store_contract.py::ai_library"):
    return (
        ("ai_core.cognition.extra_backends", script, "search_memes_backend search_meme_knowledge_backend"),
        ("ai_core.buildin_tools.meme_tools", script, "search_meme record_meme"),
        ("ai_core.meme.pack_migrate", script, "migrate_pack_sql finish_pack_payload"),
        ("ai_core.meme.library", script, "get_memes_base_path get_folder_path write_member_payloads MemeLibrary " +
         " ".join(f"MemeLibrary.{name}" for name in """
            exists get_record save_raw save_prepared move_file delete_meme drop_missing_files purge_memes
            update_tags mark_tag_failed mark_rejected search search_scored search_by_text sync_to_qdrant
            remove_from_index
         """.split())),
        ("ai_core.meme.filter", script, "MemeFilter.check_and_filter MemeFilter.increment_daily_count"),
        ("ai_core.meme.selector", script, "pick"),
        ("ai_core.persona.store", script, "find_bundle_root"),
        ("ai_core.persona.bundle", script, (
            "BundleImportResult BundleMemeTags BundleError import_bundle_dir export_persona_bundle write_zip_to_dir"
        )),
    )


def ids(rows):
    return [row.meme_id for row in rows]


async def records():
    from gsuid_core.ai_core.meme.database_model import AiMemeRecord as Record
    from gsuid_core.ai_core.meme.pack_model import PackStore as Packs

    for day, mid in enumerate(("a", "b", "c"), 1):
        await Record.insert_record(Record(
            meme_id=mid, file_path=f"{mid}.png", created_at=datetime(2026, 1, day),
            folder="common", source_user="reader", source_group="hall", assign_default_pack=True,
        ))
    assert await Record.exists_by_meme_id("a")
    assert await Record.update_record("a", dict(status="tagged", title="你好", emotion_tags=["开心"],
                                                custom_tags=["100%_"], usage_hint="打招呼"))
    assert await Record.update_record("b", dict(status="manual", description="开心地挥手"))
    assert not await Record.update_record("none", dict(title="missing"))
    await Record.record_usage("a", "hall")
    assert await Record.count_daily_by_group("hall", "2026-01-01") == 1
    assert ids(await Record.get_pending_records()) == ["c"]
    assert ids(await Record.get_all_by_status("tagged")) == ["a"]
    assert ids(await Record.get_all_by_folder("common")) == ["c", "b", "a"]
    assert ids(await Record.get_all_records_no_page("manual")) == ["b"]
    assert sorted(ids(await Record.get_by_meme_ids(["b", "a"]))) == ["a", "b"]
    assert ids(await Record.search_by_ids(["b", "a", "b", "missing"])) == ["b", "a", "b"]
    for call in (Record.get_by_folder("common"), Record.get_by_persona(""), Record.get_all_records()):
        rows, total = await call
        assert total == 3 and ids(rows) == ["c", "b", "a"]
    assert await Packs.add_member("main", "a")
    assert not await Packs.add_member("main", "a")
    await Packs.note_pending_pack("b", "main")
    assert await Packs.apply_successful_tag("b") == "main"
    await Packs.note_pending_pack("c", "main")
    assert await Record.count_incomplete_records("main") == 2
    assert ids(await Record.list_incomplete_records("main")) == ["b", "c"]
    members, count = await Record.list_pack_members("main")
    assert count == 3 and ids(members) == ["c", "b", "a"]
    assert ids(await Record.search_by_tags(["开心"], pack_ids=["main"])) == ["a", "b"]
    assert ids(await Record.search_by_tags(["100%_"])) == ["a"]
    assert ids(await Record.search_lexical_candidates(["你好"], pack_ids=["main"])) == ["a"]
    assert not await Record.search_lexical_candidates(["你好"], pack_ids=[])
    assert ids(await Record.confirm_sendable(["b", "c", "a"], ["main"])) == ["b", "a"]
    for pick, scope in ((Record.least_used_pick, "common"), (Record.least_used_pick_in_packs, ["main"])):
        assert (await pick(scope)).meme_id == "b"
    assert await Record.batch_set_enabled(["b", "b", "missing"], False) == ["b"]
    for pick, scope in ((Record.random_pick, "common"), (Record.random_pick_in_packs, ["main"])):
        assert (await pick(scope)).meme_id == "a"
    assert ids(await Record.confirm_sendable(["b", "a"], ["main"])) == ["a"]
    return dict(stats=await Record.get_stats(), personas=await Record.get_distinct_personas(),
                purge=await Record.list_for_purge(status="manual"))


async def packs():
    from gsuid_core.ai_core.meme.database_model import AiMemeRecord as Record
    from gsuid_core.ai_core.meme.pack_model import DEFAULT_PACK_ID
    from gsuid_core.ai_core.meme.pack_model import PackStore as Packs
    from gsuid_core.ai_core.persona.store import write_source
    from gsuid_core.ai_core.resource import PERSONA_PATH

    await Packs.ensure_default_pack()
    collected = await Packs.ensure_collected_pack()
    assert collected == await Packs.ensure_collected_pack()
    await Packs.mount_default_pack("pilot")
    assert await Packs.add_bind_if_missing("pilot", "main")
    assert not await Packs.add_bind_if_missing("pilot", "main")
    assert await Packs.bind_count("pilot") == 2
    assert await Packs.pack_ids_for_persona("pilot") == [DEFAULT_PACK_ID, "main"]
    await Packs.replace_binds("pilot", ["main"])
    assert await Packs.rename_pack("main", "常用")
    assert await Packs.get_pack("main") == await Packs.get_by_name("常用") == await Packs.ensure_named_pack("常用")
    assert sorted(await Packs.member_meme_ids("main")) == ["a", "b"]
    mapping = await Packs.pack_ids_by_memes(["a", "a", "c"])
    assert mapping == {"a": ["main"], "c": []}
    summaries = [asdict(pack) for pack in await Packs.list_summaries()]
    main, = [s for s in summaries if s["pack_id"] == "main"]
    assert (main["member_count"], main["tagged_count"], main["bound_personas"]) == (3, 2, ["pilot"])
    assert await Packs.remove_members("main", ["c"]) == ["c"]
    assert not (await Record.get_by_meme_id("c")).pending_pack_id
    await Packs.prepare_retag("a")
    assert not (await Record.get_by_meme_id("a")).assign_default_pack
    await Packs.create_pack("同步", "managed")
    await Packs.add_member("managed", "a")
    (PERSONA_PATH / "fixture").mkdir(parents=True, exist_ok=True)
    write_source("fixture", dict(source="git", repo_url="", repo_name="fixture", packs=["同步"]))
    assert await Packs.set_meme_packs("a", ["missing"]) == ["managed"]
    assert await Packs.set_meme_packs("b", ["main", "managed"]) == ["main"]
    await Packs.note_pending_pack("c", "missing")
    await Packs.clear_pending_pack("c")
    assert not (await Record.get_by_meme_id("c")).pending_pack_id
    await Packs.note_pending_pack("c", "main")
    deleted = await Packs.delete_pack("main")
    assert deleted.lost_personas == ["pilot"] and deleted.meme_ids == ["b"] and deleted.pending_meme_ids == ["c"]
    assert await Packs.pack_ids_of_meme("a") == ["managed"]
    await Packs.add_member(DEFAULT_PACK_ID, "b")
    await Packs.reject_meme("b")
    assert not await Packs.pack_ids_of_meme("b")
    await Packs.add_member(DEFAULT_PACK_ID, "b")
    await Packs.delete_members_of_meme("b")
    await Packs.add_member(DEFAULT_PACK_ID, "c")
    await Packs.delete_members_of_memes(["c"])
    assert not await Packs.member_meme_ids(DEFAULT_PACK_ID)
    await Packs.mount_default_pack("copy")
    assert await Packs.delete_binds_for_persona("copy") == 1
    assert await Record.delete_by_meme_id("c") and not await Record.delete_by_meme_id("c")
    assert await Record.delete_by_meme_ids(["b", "missing"]) == 1
    return dict(summaries=summaries, deleted=asdict(deleted), remaining=ids(await Record.get_all_records_no_page()))


async def observe():
    from gsuid_core.ai_core.meme.database_model import AiMemeKnowledge as Terms
    from gsuid_core.ai_core.meme.pack_model import AiMemePackMigration as Migration
    from gsuid_core.ai_core.meme.pack_model import PackStore

    assert not await Migration.has_at_least(3)
    await Migration.mark(3)
    await Migration.mark(3)
    assert await Migration.has_at_least(2) and not await Migration.has_at_least(4)
    await PackStore.create_pack("临时", "main")
    report = dict(records=await records(), packs=await packs())
    await Terms.upsert_term(bot_id="example", term="打卡", meaning="签到", confidence=0.4)
    params = dict(bot_id="example", term="打卡", scope_key="group:hall")
    term = await Terms.upsert_term(**params, meaning=" 留念 ", confidence=0.8)
    assert (await Terms.upsert_term(**params, meaning="弱匹配", confidence=0.2)).meaning == "留念"
    await Terms.bump_hit(term.id)
    global_hit, = await Terms.match_terms("来打卡", bot_id="example")
    hit, = await Terms.match_terms("来打卡", bot_id="example", scope_key="group:hall")
    assert global_hit.meaning == "签到" and hit.meaning == "留念" and hit.use_count == 1 and hit.last_hit_at
    report["term"] = [global_hit.meaning, hit.id, hit.meaning, hit.use_count]
    return report


async def boundaries(group_term_id):
    from gsuid_core.ai_core.meme.database_model import AiMemeKnowledge as Terms
    from gsuid_core.ai_core.meme.database_model import AiMemeRecord as Record
    from gsuid_core.ai_core.meme.pack_model import PackStore as Packs
    from gsuid_core.utils.database.base_models import with_session
    from plugin_bindings import binding_scope
    from service_settings import management_scope
    from sqlalchemy.exc import IntegrityError

    @with_session
    async def generic_write(cls, session):
        raise AssertionError("generic ORM granted a read-only owner a write session")

    for actor, adapter in (("other", "example"), ("reader", "other")):
        with binding_scope(actor, adapter, True):
            assert not await Record.exists_by_meme_id("a") and not await Packs.list_summaries()
            assert not await Terms.match_terms("打卡", bot_id=adapter)
    with binding_scope("reader", "example", True):
        assert await Record.exists_by_meme_id("a")
        await denied(lambda: Record.delete_by_meme_id("a"))
        await denied(lambda: asyncio.create_task(Packs.list_summaries()))
    with binding_scope("reader", "example", True, preferences=True):
        with management_scope(writable=False):
            assert await Packs.get_pack("managed")
            await denied(lambda: Packs.delete_pack("managed"))
            await denied(lambda: generic_write(Record))
        await denied(
            lambda: Terms.match_terms("打卡", bot_id="foreign"),
            lambda: Terms.bump_hit(group_term_id),
            lambda: Terms.match_terms("打卡", bot_id="example", scope_key="group:elsewhere"),
            lambda: Record.update_record("a", {"source_user": "foreign"}),
            lambda: Record.insert_record(Record(meme_id="d", file_path="d.png", source_user="foreign")),
            lambda: Record.update_record("a", {"_sa_instance_state": None}),
        )
        assert await Packs.get_pack("managed") and not await Record.exists_by_meme_id("d")
        await Packs.replace_binds("pilot", ["managed"])
        with raises(IntegrityError):
            await Packs.replace_binds("pilot", ["duplicate", "duplicate"])
        assert await Packs.pack_ids_for_persona("pilot") == ["managed"]
    with binding_scope("reader", "example", False, preferences=True), refused():
        await Record.exists_by_meme_id("a")


async def upgrade(runtime):
    """The first authorized write must preserve existing persona bindings."""
    from gsuid_core.ai_core.meme.database_model import AiMemeRecord
    from gsuid_core.ai_core.meme.pack_model import (
        AiMemePack,
        AiPersonaMemeBind,
        PackStore,
    )
    from plugin_bindings import binding_scope
    from sqlalchemy import create_engine, inspect
    from sqlalchemy.engine import URL

    path = runtime.orm.partition_path("ai-persona", ("example", "legacy"))
    engine = create_engine(URL.create("sqlite", database=str(path)))
    try:
        with engine.begin() as conn:
            AiMemePack.__table__.create(conn)
            AiPersonaMemeBind.__table__.create(conn)
            conn.execute(AiMemePack.__table__.insert(), dict(pack_id="old", name="existing"))
            conn.execute(AiPersonaMemeBind.__table__.insert(), dict(persona_name="pilot", pack_id="old"))
        with binding_scope("legacy", "example", True):
            assert await PackStore.pack_ids_for_persona("pilot") == ["old"]
            assert not inspect(engine).has_table("aimemerecord")
        with binding_scope("legacy", "example", True, writable=True):
            await AiMemeRecord.insert_record(AiMemeRecord(meme_id="new", file_path="metadata"))
            assert await PackStore.add_member("old", "new")
            old, = await PackStore.list_summaries()
            assert (old.name, old.bound_personas, old.member_count) == ("existing", ["pilot"], 1)
    finally:
        engine.dispose()


async def library(loader):
    from gsuid_core.ai_core.meme.filter import MemeFilter
    from gsuid_core.ai_core.meme.library import (
        MemeLibrary as Library,
    )
    from gsuid_core.ai_core.meme.library import (
        get_folder_path,
        get_memes_base_path,
        write_member_payloads,
    )
    from gsuid_core.ai_core.meme.pack_model import PackStore
    from gsuid_core.ai_core.meme.selector import pick
    from gsuid_core.ai_core.persona import Persona
    from gsuid_core.ai_core.persona.config import persona_config_manager as manager

    data = png("plum")
    for width, height, accepted in ((128, 96, True), (9, 9, False)):
        assert bool(await MemeFilter.check_and_filter(data, "image/png", width, height, "hall")) == accepted
    row = await Library.save_raw(data, "image/png", source_group="hall", source_user="reader")
    assert row is not None
    await MemeFilter.increment_daily_count("hall")
    mid = row.meme_id
    assert await Library.exists(mid) and not await Library.exists("missing")
    assert await Library.save_raw(data, "image/png") is None
    original = get_memes_base_path() / row.file_path
    assert original.is_file() and await Library.move_file(mid, "common")
    moved = get_folder_path("common") / original.name
    assert not original.exists() and moved.is_file()
    assert await Library.update_tags(mid, title="微笑", status="manual", emotion_tags=["早安"], enabled=True)
    pack = await PackStore.ensure_named_pack("Spring")
    assert await PackStore.add_member(pack.pack_id, mid)
    await Persona.get("Pilot").save_content("example")
    assert manager.get_config("Pilot").set_config("allow_meme_reply", True)
    assert await PackStore.add_bind_if_missing("Pilot", pack.pack_id)
    record = await Library.get_record(mid)
    await Library.sync_to_qdrant(record)
    await write_member_payloads([mid])
    assert not await Library.search([1.0, 0.0])
    scored, = await Library.search_scored("微笑", pack_ids=[pack.pack_id])
    assert scored.record.meme_id == mid and scored.lexical_score > 0.0
    match, = await Library.search_by_text("微笑", folder="common")
    assert match.meme_id == mid
    assert not await Library.search_by_text("微笑", folder="inbox")
    from gsuid_core.ai_core.buildin_tools.meme_tools import record_meme, search_meme
    from gsuid_core.ai_core.cognition import CogKind, CogScope, search_cognition
    from gsuid_core.ai_core.meme.pack_migrate import (
        finish_pack_payload,
        migrate_pack_sql,
    )
    from gsuid_core.ai_core.meme.pack_model import AiMemePackMigration
    from gsuid_core.models import Event

    ev = Event(user_id="reader", user_type="group", group_id="hall", bot_id="example", msg_id="msg")
    assert manager.set_channel_scopes("Pilot", group_scope="all")[0]
    assert manager.get_persona_for_session(ev.session_id) == "Pilot"
    found = await search_meme(ev, "微笑")
    assert mid in found and "早安" in found
    saved = await record_meme(ev, "微笑", "招呼")
    assert "微笑" in saved
    if loader:
        from service_settings import management_scope

        with management_scope(writable=False), refused():
            await record_meme(ev, "invalid", "invalid")
        foreign = Event(user_id="reader", user_type="group", group_id="elsewhere", bot_id="example")
        await denied(lambda: record_meme(foreign, "invalid", "invalid"))
    kinds = frozenset((CogKind.MEME, CogKind.MEME_KNOWLEDGE))
    scope = CogScope(user_id="reader", group_id="hall", bot_id="example", persona_name="Pilot")
    matches = await search_cognition("微笑", kinds=kinds, scope=scope)
    assert {hit.kind for hit in matches} == kinds
    first, reason = await pick("微笑", "Pilot", "session")
    second, cooldown = await pick("微笑", "Pilot", "session")
    assert first.meme_id == mid and second is None
    for expected in ((1, 0), (0, 0)):
        assert await migrate_pack_sql() == expected
    await finish_pack_payload()
    assert await AiMemePackMigration.has_at_least(1) and not await AiMemePackMigration.has_at_least(2)
    if loader:
        await file_boundaries(mid, data, moved)
    await Library.remove_from_index(mid)
    await Library.mark_tag_failed(mid)
    await Library.mark_rejected(mid, 0.95)
    rejected = await Library.get_record(mid)
    assert rejected.status == "rejected" and rejected.folder == "rejected"
    assert await Library.delete_meme(mid) and not await Library.exists(mid)
    lost = await Library.save_raw(png("purple"), "image/png")
    (get_memes_base_path() / lost.file_path).unlink()
    assert await Library.drop_missing_files() == 1
    for color in ("green", "red"):
        assert await Library.save_raw(png(color), "image/png")
    count, errors = await Library.purge_memes(folder="inbox", batch_size=1)
    assert count == 2 and not errors
    return [row.width, row.height, scored.lexical_score, scored.score, reason, cooldown,
            rejected.status, count, moved.exists(), [hit.source for hit in matches], found.replace(mid, "id"), saved]


async def file_boundaries(mid, data, path):
    from gsuid_core.ai_core.meme.library import MemeLibrary as Library
    from gsuid_core.ai_core.meme.library import get_folder_path
    from plugin_bindings import binding_scope
    from service_settings import management_scope

    with management_scope(writable=False):
        await denied(lambda: Library.delete_meme(mid))
        await denied(lambda: Library.move_file(mid, "other"))
    with binding_scope("other", "example", True, preferences=True):
        assert not await Library.exists(mid)
        assert not (get_folder_path("common") / path.name).exists()
        await denied(lambda: Library.save_raw(data, "image/png", source_user="reader"))
    assert path.is_file() and await Library.exists(mid)


async def in_library(side, worker, observe, after=None, *, with_cognition=False):
    if select_side(side, worker):
        from gsuid_core.ai_core.meme import database_model as records
        from gsuid_core.ai_core.meme import pack_model as packs

        models = [records.AiMemeRecord, records.AiMemeKnowledge, packs.AiMemePack,
                  packs.AiMemePackItem, packs.AiMemePackMigration, packs.AiPersonaMemeBind]
        if with_cognition:
            from gsuid_core.ai_core.cognition.nodes import AICogNode

            models.append(AICogNode)
        async with in_memory(*models, checkfirst=False):
            return await observe()

    import game_profile
    from plugin_bindings import binding_scope
    from target_transport import command_reply

    async with installed(game_profile.PACKAGE, package=True) as runtime:
        from gsuid_core.ai_core.meme.pack_model import PackStore

        async with managed_database(runtime):
            route = dict(actor_id="reader", adapter_id="example", message_id="msg", group_id="hall",
                         conversation_kind="group")
            with binding_scope("reader", "example", True, preferences=True), command_reply(route, ordered=False):
                report = await observe()
            if after is not None:
                await after(runtime, report)
    with binding_scope("reader", "example", True), refused():
        await PackStore.list_summaries()
    return report


async def exercise_meme_store(side, worker):
    async def checks(runtime, report):
        await boundaries(report["term"][1])
        await upgrade(runtime)

    return await in_library(side, worker, observe, checks)


async def exercise_library(side, worker):
    async def observe():
        return {"library": await library(side == "loader"), "bundle": await bundle(side == "loader")}

    return await in_library(side, worker, observe, with_cognition=True)
