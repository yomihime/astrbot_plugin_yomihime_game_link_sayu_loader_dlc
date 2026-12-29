"""Persona deployment, bundle archives, portraits, kit activation and context rendering."""

import json
from contextlib import ExitStack
from dataclasses import asdict
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from contracts.ai.fixtures import create_tables, installed, managed_database, native_database, select_side
from contracts.support.worker_cases import denied_call, raises, refused


def probes(script="tests/contracts/ai/ai_persona_contract.py"):
    return (
        ("ai_core.persona.config", script, "rewrite_config_bytes_with_deployment"),
        ("ai_core.persona.config.PersonaConfigManager", script, (
            "snapshot_channel_deployment restore_channel_deployment validate_channel_scopes "
            "find_channel_conflicts set_channel_scopes set_scope set_target_groups set_target_users "
            "assign_target_to_persona apply_field_updates set_ai_mode set_aside_probability "
            "set_aside_allow_tools set_autonomy_settings delete_persona_config"
        )),
        ("ai_core.persona.store", script, (
            "PersonaSource read_source write_source is_git_managed drop_source installed_git_personas is_repo_pack"
        )),
        ("ai_core.persona.appearance", script, (
            "compose_appearance_card appearance_path load_appearance_card load_appearance_line "
            "list_trusted_image_paths bytes_from_image_ref visual_fingerprint trusted_dhashes "
            "match_trusted_image format_look_identity_note refresh_appearance_card refresh_all_appearance_cards"
        )),
    )


def png(color, *, mode="RGB", size=(128, 96)):
    from PIL import Image

    stream = BytesIO()
    Image.new(mode, size, color).save(stream, "PNG")
    return stream.getvalue()


def packed(files):
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        for path, content in files.items():
            archive.writestr(path, content)
    return stream.getvalue()


async def bundle(loader):
    from gsuid_core.ai_core.meme.library import MemeLibrary as Library
    from gsuid_core.ai_core.persona import Persona, store
    from gsuid_core.ai_core.persona import bundle as api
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
    from port_errors import Unsupported
    from service_settings import management_scope

    denied = store.PERSONA_REPO_PATH / "denied"
    with management_scope(writable=False):
        denied_call(lambda: api.write_zip_to_dir(data, denied))
        with refused():
            await api.export_persona_bundle(name)
    with binding_scope("another", "example", True, preferences=True):
        with refused():
            await api.import_bundle_dir(path / "sample")
    for invalid in ("../escape", "NUL", "/absolute", "PERSONA.md", "persona.md/extra"):
        with TestCase().assertRaises((UnsafeArchiveError, Unsupported)):
            api.write_zip_to_dir(packed({"persona.md": "safe", invalid: "invalid"}), denied)
    assert not denied.exists()


async def portraits(name, loader):
    from base64 import b64encode
    from gsuid_core.ai_core.persona import appearance as api

    dark, light = (png(value, mode="L", size=(20, 24)) for value in (10, 225))
    path = api.appearance_path(name)
    assert not await api.refresh_appearance_card(name)
    assert api.bytes_from_image_ref("data:image/png;base64," + b64encode(dark).decode()) == dark
    assert api.visual_fingerprint(dark) == (0, 10) and not api.visual_fingerprint(b"invalid")
    assert not api.trusted_dhashes(name)
    path.with_name("avatar.png").write_bytes(dark)
    refs = path.parent / "self_refs"
    refs.mkdir()
    extra = refs / "night.png"
    extra.write_bytes(light)
    assert [item.name for item in api.list_trusted_image_paths(name)] == ["avatar.png", "night.png"]
    assert api.match_trusted_image(name, dark) and api.match_trusted_image(name, light)
    assert api.format_look_identity_note(name, dark) == api.HIT_SELF_NOTE
    extra.unlink()
    assert not api.match_trusted_image(name, light)
    if loader:
        with refused():
            await api.refresh_appearance_card(name)
        assert not path.exists() and not api.list_trusted_image_paths("../foreign")
    card = api.compose_appearance_card("摘要：深色头像\n示例")
    path.write_text(card, encoding="utf8")
    assert api.load_appearance_card(name) == "摘要：深色头像\n示例"
    assert await api.refresh_appearance_card(name) == api.load_appearance_line(name) == "深色头像"
    await api.refresh_all_appearance_cards()
    assert not api.format_look_identity_note(name, light, allow_card_fallback=False)
    return [api.trusted_dhashes(name), api.format_look_identity_note(name, light)]


async def observe_persona(loader):
    from gsuid_core.ai_core.persona import Persona, store
    from gsuid_core.ai_core.persona.config import (
        PersonaConfigManager,
        rewrite_config_bytes_with_deployment,
    )
    from gsuid_core.ai_core.persona.config_rules import AutonomySettings

    a, b = "Reader", "Editor"
    for name in (a, b):
        await Persona.get(name).save_content(name)
    config_path = Persona.get(a).dir_path / "config.json"
    config_path.write_text(json.dumps({"scope": {"data": "global_group"}}), encoding="utf8")
    manager = PersonaConfigManager()
    snapshot = manager.snapshot_channel_deployment(a)
    assert (snapshot.group_scope, snapshot.private_scope) == ("all", "off")
    assert json.loads(config_path.read_bytes())["group_scope"]["data"] == "all"
    assert not manager.validate_channel_scopes(b, group_scope="unknown")[0]
    assert not manager.set_channel_scopes(b, group_scope="all")[0]
    assert manager.snapshot_channel_deployment(a) == snapshot
    conflicts = manager.find_channel_conflicts(b, group_scope="all")
    assert conflicts
    assert manager.set_channel_scopes(b, group_scope="all", takeover_conflicts=True)[0]
    assert manager.snapshot_channel_deployment(a).group_scope == "off"
    assert manager.set_scope(b, "disabled")[0]
    assert manager.restore_channel_deployment(a, snapshot)
    assert manager.set_channel_scopes(a, group_scope="specific", private_scope="specific")[0]
    assert manager.set_channel_scopes(b, private_scope="specific")[0]
    assert manager.set_target_groups(a, [" g ", "g", "h"])[0]
    assert manager.set_target_users(a, ["r", "s"])[0]
    assert manager.assign_target_to_persona(b, "r", is_private=True)[0]
    state = manager.snapshot_channel_deployment(a)
    assert state.target_groups == ("g", "h") and state.target_users == ("s",)
    assert manager.snapshot_channel_deployment(b).target_users == ("r",)
    assert manager.set_ai_mode(a, ["提及应答"])[0]
    assert manager.set_aside_probability(a, "aside_text_probability", 0.125)[0]
    assert not manager.set_aside_probability(a, "aside_text_probability", 1.5)[0]
    assert manager.set_aside_allow_tools(a, True)[0]
    assert not manager.set_autonomy_settings(a, AutonomySettings(active_hours=["bad"]))[0]
    assert manager.set_autonomy_settings(a, AutonomySettings(active_hours=["08:00-12:00"]))[0]
    assert manager.apply_field_updates(a, {"chat_style": 61, "keywords": ["red"]})[0]
    before = config_path.read_bytes()
    assert not manager.apply_field_updates(a, {"chat_style": 43, "absent": True})[0]
    assert config_path.read_bytes() == before
    assert manager.get_persona_config_dict(a)["chat_style"] == 61
    assert rewrite_config_bytes_with_deployment(b"{", snapshot) is None
    data = json.loads(rewrite_config_bytes_with_deployment(before, snapshot))
    assert data["group_scope"]["data"] == "all" and data["target_users"]["data"] == []
    assert PersonaConfigManager().snapshot_channel_deployment(a) == state

    record = store.PersonaSource(source="git", repo_url="https://example.invalid/fixture",
                                 repo_name="fixture", branch="main", bundle_dir="bundle",
                                 installed_at=100.0, commit="sample", packs=["garden"])
    assert not store.is_git_managed(a)
    store.write_source(a, record)
    assert store.read_source(a) == record
    assert store.installed_git_personas()[a] == record and store.is_repo_pack("garden")
    if loader:
        from port_errors import Unsupported
        from service_settings import management_scope

        with management_scope(writable=False):
            for call in (lambda: store.drop_source(a), lambda: store.write_source(a, record),
                         lambda: manager.set_scope(a, "disabled"), lambda: manager.delete_persona_config(a),
                         lambda: manager.assign_target_to_persona(a, "r", is_private=True)):
                denied_call(call)
            assert manager.snapshot_channel_deployment(a) == state and store.is_git_managed(a)
        with TestCase().assertRaises((ValueError, Unsupported)):
            store.write_source("../foreign", record)
    store.drop_source(a)
    assert not store.is_repo_pack("garden")
    assert manager.delete_persona_config(b)
    assert not (Persona.get(b).dir_path / "config.json").exists()
    return {"migration": asdict(snapshot), "conflicts": conflicts, "routing": asdict(state),
            "portraits": await portraits(a, loader),
            "fields": {key: data[key]["data"] for key in (
                "active_hours", "aside_text_probability", "aside_allow_tools", "chat_style", "keywords", "ai_mode"
            )}}


async def statistics_events(manager, loader):
    from gsuid_core.ai_core.statistics.error_events import (
        append_error_event,
        events_dir,
        read_error_events,
    )

    manager.record_error("read", "first\n  item")
    today = manager._today
    append_error_event(today, "", "second")
    assert events_dir().is_dir()
    entries = read_error_events(today, today)
    result = [(row["error_type"], row["message"]) for row in entries]
    assert result == [("read", "first item"), ("unknown", "second")]
    if loader:
        from plugin_bindings import binding_scope

        denied_call(lambda: append_error_event("../foreign", "bad"))
        with binding_scope("another", "test", True, preferences=True):
            assert not read_error_events(today, today)
        with binding_scope("reader", "test", True):
            denied_call(lambda: manager.record_error("denied"))
        assert read_error_events(today, today) == entries
    return result


async def observe_kit(loader):
    from gsuid_core.ai_core import hooks, kits
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.kits.compose import compose_dynamic_context
    from gsuid_core.ai_core.relationship import view_from_score
    from gsuid_core.models import Event

    active = {
        "mood": 2, "self_cognition": 2, "group_profile": 2, "planning_context": 2, "inbox": 1, "evidence": 1,
        "scaffold": 1, "statistics": 1, "persona_identity": 1,
    }
    enabled = [slot.default_kit_id for slot in kits.KIT_SLOTS if slot.name in active]
    count = sum(active.values())
    kits.clear_kits()
    hooks.clear_hooks()
    with patch.object(ai_config.get_config("enable"), "data", False):
        assert await kits.load_enabled_kits() == [] and not kits.list_kits()

    with ExitStack() as config:
        for key in ("enable", "agent_hooks_enable"):
            config.enter_context(patch.object(ai_config.get_config(key), "data", True))
        for slot in kits.KIT_SLOTS:
            if slot.name not in active:
                config.enter_context(patch.object(ai_config.get_config(f"kit_slots.{slot.name}"), "data", kits.OFF))
        assert await kits.load_enabled_kits() == enabled
        assert await kits.load_enabled_kits() == [] and hooks.hook_count() == count
        catalog = [(k.kit_id, k.slot, k.display_name, k.sealed, k.owns_tools, k.init_step is not None)
                   for k in kits.list_kits()]
        assert len(catalog) == len(kits.KIT_SLOTS)
        from gsuid_core.ai_core.kits import evidence, favorability, memory, scaffold
        from gsuid_core.ai_core.memory.retrieval.prompt_render import MemoryContext
        from gsuid_core.ai_core.persona import placeholder_preview as preview
        from gsuid_core.ai_core.persona import save_persona
        from gsuid_core.ai_core.statistics import statistics_manager

        await save_persona("pilot", "Read local notes.")
        example = preview.active_placeholder_preview()
        assert example["shared"]["date"]
        result_preview = preview.preview_persona("pilot")
        assert result_preview["values"]["char_name"] == "pilot"

        standalone = scaffold.ScaffoldKit("fixture", "scaffold", "fixture")
        idle = hooks.AgentHookContext(point=hooks.AgentHookPoint.COMPOSE_CONTEXT)
        await standalone.inject_style(idle)
        assert not idle.blocks
        idle.recent_report_titles = ("月度汇总",)
        await standalone.inject_style(idle)
        assert "月度汇总" in idle.blocks["report_titles"]
        ev = Event(user_id="reader", bot_id="test", bot_self_id="fixture", user_type="direct",
                   msg_id="first", raw_text="mint", text="mint", user_pm=6)
        ctx = hooks.AgentHookContext(point=hooks.AgentHookPoint.COMPOSE_CONTEXT, ev=ev, persona_name="pilot",
                                     query="mint", recent_report_titles=("one", "two", "three", "four"))
        text, actionable = await compose_dynamic_context(ctx)
        assert "pilot" in text and "two、three、four" in text and "one" not in text and not actionable
        ctx.relationship = view_from_score(45, False, vibe="friendly", callbacks=("coffee",))
        await favorability.KIT.inject(ctx)
        assert "coffee" in ctx.blocks["relationship"]
        ctx.intent = "kit_test"
        await hooks.fire_hooks(hooks.AgentHookPoint.CLASSIFY, ctx)
        assert statistics_manager._bot_state.intents["kit_test"] == 1
        result = dict(catalog=catalog, slots=kits.slot_health(), text=text, blocks=ctx.blocks, report=idle.blocks,
                      errors=await statistics_events(statistics_manager, loader),
                      preview=result_preview, enabled_names=preview.enabled_persona_names(),
                      memory=memory.format_retrieved_memory(idle, MemoryContext()),
                      query=memory.retrieve_query_for_search("mint"), prefetch=memory.should_prefetch_memory(ctx),
                      scope=memory.cog_scope_from_ctx(ctx).group_id, elapsed=evidence._fmt_rel(100, 80))
        if loader:
            for kit in kits.list_kits():
                if kit.kit_id in enabled:
                    continue
                with refused():
                    kits.enable_kit(kit.kit_id)
                assert not kits.occupants_of(kit.slot)
            assert hooks.hook_count() == count
        assert kits.unload_all_kits() == len(enabled) and not hooks.hook_count()
        kits.clear_kits()
        with patch.object(ai_config.get_config("kit_slots.scaffold"), "data", kits.OFF):
            assert await kits.load_enabled_kits() == [key for key in enabled if key != "gscore.scaffold"]
            assert kits.get_kit("gscore.scaffold") is scaffold.KIT
            assert not kits.occupants_of("scaffold")
        kits.unload_all_kits()
        if loader:
            config.close()
            # Default configuration includes unsupported kits. The native
            # loader isolates failures and only reports real registrations.
            assert await kits.load_enabled_kits() == enabled
            assert hooks.hook_count() == count
            kits.unload_all_kits()
        return result


async def exercise_persona(side, worker):
    if select_side(side, worker):
        return await observe_persona(False)
    from service_settings import management_scope

    async with installed("PersonaProbe"):
        with management_scope(writable=True):
            return await observe_persona(True)


async def exercise_kit(side, worker):
    if select_side(side, worker):
        from gsuid_core.ai_core.meme.pack_model import AiMemePack, AiPersonaMemeBind
        from gsuid_core.ai_core.planning.models import AIAgentTask

        async with native_database() as db:
            await create_tables(db.engine, AiMemePack, AiPersonaMemeBind, AIAgentTask)
            return await observe_kit(False)
    import game_profile

    assert game_profile.OFFLINE and game_profile.LOCAL_AI_TOOLS
    async with installed(game_profile.PACKAGE, package=True) as runtime:
        from plugin_bindings import binding_scope

        async with managed_database(runtime):
            with binding_scope("reader", "test", True, preferences=True):
                result = await observe_kit(True)
            from gsuid_core.ai_core.kits.scaffold import KIT
    denied_call(lambda: KIT.register())
    return result
