"""Compare original library, image pick, persona import/export and deployment handling."""

from io import BytesIO
import json
from pathlib import Path
import sys
from unittest import TestCase
from zipfile import ZipFile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.ai.ai_meme_store_contract import in_library  # noqa: E402
from contracts.storage.orm_retention_contract import raises  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


def probes(script="tests/contracts/ai/ai_library_contract.py"):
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


def png(color):
    from PIL import Image

    stream = BytesIO()
    Image.new("RGB", (128, 96), color).save(stream, "PNG")
    return stream.getvalue()


def packed(files):
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        for path, content in files.items():
            archive.writestr(path, content)
    return stream.getvalue()


async def library(loader):
    from gsuid_core.ai_core.meme.filter import MemeFilter
    from gsuid_core.ai_core.meme.library import (
        MemeLibrary as Library, get_folder_path, get_memes_base_path, write_member_payloads,
    )
    from gsuid_core.ai_core.meme.pack_model import PackStore
    from gsuid_core.ai_core.meme.selector import pick
    from gsuid_core.ai_core.persona import Persona
    from gsuid_core.ai_core.persona.config import persona_config_manager as manager

    data = png("plum")
    assert await MemeFilter.check_and_filter(data, "image/png", 128, 96, "hall")
    assert not await MemeFilter.check_and_filter(data, "image/png", 9, 9, "hall")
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
    from gsuid_core.ai_core.cognition import CogScope, CogKind, search_cognition
    from gsuid_core.ai_core.buildin_tools.meme_tools import search_meme, record_meme
    from gsuid_core.ai_core.meme.pack_migrate import migrate_pack_sql, finish_pack_payload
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
        from port_errors import Unsupported
        from service_settings import management_scope

        with management_scope(writable=False), raises(Unsupported):
            await record_meme(ev, "invalid", "invalid")
        foreign = Event(user_id="reader", user_type="group", group_id="elsewhere", bot_id="example")
        with raises(Unsupported):
            await record_meme(foreign, "invalid", "invalid")
    kinds = frozenset((CogKind.MEME, CogKind.MEME_KNOWLEDGE))
    scope = CogScope(user_id="reader", group_id="hall", bot_id="example", persona_name="Pilot")
    matches = await search_cognition("微笑", kinds=kinds, scope=scope)
    assert {hit.kind for hit in matches} == kinds
    first, reason = await pick("微笑", "Pilot", "session")
    second, cooldown = await pick("微笑", "Pilot", "session")
    assert first.meme_id == mid and second is None
    assert await migrate_pack_sql() == (1, 0)
    assert await migrate_pack_sql() == (0, 0)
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
    from gsuid_core.ai_core.meme.library import MemeLibrary as Library, get_folder_path
    from plugin_bindings import binding_scope
    from service_settings import management_scope
    from port_errors import Unsupported

    with management_scope(writable=False):
        with raises(Unsupported):
            await Library.delete_meme(mid)
        with raises(Unsupported):
            await Library.move_file(mid, "other")
    with binding_scope("other", "example", True, preferences=True):
        assert not await Library.exists(mid)
        assert not (get_folder_path("common") / path.name).exists()
        with raises(Unsupported):
            await Library.save_raw(data, "image/png", source_user="reader")
    assert path.is_file() and await Library.exists(mid)


async def bundle(loader):
    from gsuid_core.ai_core.meme.library import MemeLibrary as Library
    from gsuid_core.ai_core.persona import bundle as api, store, Persona
    from gsuid_core.ai_core.persona.config import persona_config_manager as manager

    root = store.PERSONA_REPO_PATH / "upload"
    name = "Lily"
    files = {
        "sample/manifest.json": json.dumps(dict(format=api.BUNDLE_FORMAT, version="1.0", persona_name=name)),
        "sample/persona.md": "local role",
        "sample/config.json": json.dumps({"scope": {"data": "global_group"}}),
        "sample/appearance.txt": "violet",
        "sample/audio.mp3": b"audio fixture",
        "sample/avatar.png": png("ivory"),
        "sample/packs/Evening/fan.png": png("violet"),
        "sample/packs/Evening/tags.json": json.dumps([dict(file="fan.png", title="挥手", custom_tags=["招呼"])]),
    }
    api.write_zip_to_dir(packed(files), root)
    folder = store.find_bundle_root(root)
    assert folder == root / "sample"
    result = await api.import_bundle_dir(folder)
    assert result.created and result.persona_name == name
    assert len(result.imported_ids) == len(result.linked_ids) == len(result.pack_ids) == 1
    row = await Library.get_record(result.imported_ids[0])
    assert row.title == "挥手" and row.custom_tags == ["招呼"]
    assert manager.snapshot_channel_deployment(name).group_scope == "off"
    assert manager.set_target_groups(name, ["private-group"])[0]
    deployment = manager.snapshot_channel_deployment(name)
    data = await api.export_persona_bundle(name)
    with ZipFile(BytesIO(data)) as archive:
        names = sorted(archive.namelist())
        assert archive.read("persona.md") == b"local role"
        assert archive.read("audio.mp3") == b"audio fixture"
        assert b"private-group" not in archive.read("config.json")
        assert json.loads(archive.read("packs/Evening/tags.json"))[0]["title"] == row.title
    restored = store.PERSONA_REPO_PATH / "restore"
    api.write_zip_to_dir(data, restored)
    again = await api.import_bundle_dir(restored)
    assert not again.created and not again.imported_ids and not again.linked_ids
    assert manager.snapshot_channel_deployment(name) == deployment
    assert await Persona.get(name).load_content() == "local role"
    with raises(api.BundleError):
        await api.export_persona_bundle("missing")
    if loader:
        await archive_boundaries(api, store, name, root, data)
    return [name, row.title, row.custom_tags, len(result.imported_ids), len(again.imported_ids),
            [p for p in names if not p.endswith(".png")], sum(p.endswith(".png") for p in names)]


async def archive_boundaries(api, store, name, path, data):
    from gsuid_core.utils.zip_safe import UnsafeArchiveError
    from plugin_bindings import binding_scope
    from service_settings import management_scope
    from port_errors import Unsupported

    denied = store.PERSONA_REPO_PATH / "denied"
    with management_scope(writable=False):
        with raises(Unsupported):
            api.write_zip_to_dir(data, denied)
        with raises(Unsupported):
            await api.export_persona_bundle(name)
    with binding_scope("another", "example", True, preferences=True):
        with raises(Unsupported):
            await api.import_bundle_dir(path / "sample")
    for invalid in ("../escape", "NUL", "/absolute", "PERSONA.md", "persona.md/extra"):
        with TestCase().assertRaises((UnsafeArchiveError, Unsupported)):
            api.write_zip_to_dir(packed({"persona.md": "safe", invalid: "invalid"}), denied)
    assert not denied.exists()


async def exercise(side, worker):
    async def observe():
        return {"library": await library(side == "loader"), "bundle": await bundle(side == "loader")}

    return await in_library(side, worker, observe, with_cognition=True)


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
