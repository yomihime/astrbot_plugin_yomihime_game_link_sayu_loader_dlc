"""Compare private persona deployment, legacy migration and repository markers."""

from dataclasses import asdict
import json
from pathlib import Path
import sys
from unittest import TestCase

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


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


async def portraits(name, loader):
    from base64 import b64encode
    from io import BytesIO

    from PIL import Image
    from gsuid_core.ai_core.persona import appearance as api

    def png(shade):
        data = BytesIO()
        Image.new("L", (20, 24), shade).save(data, format="PNG")
        return data.getvalue()

    dark, light = png(10), png(225)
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
        from port_errors import Unsupported

        with TestCase().assertRaises(Unsupported):
            await api.refresh_appearance_card(name)
        assert not path.exists() and not api.list_trusted_image_paths("../foreign")
    card = api.compose_appearance_card("摘要：深色头像\n示例")
    path.write_text(card, encoding="utf8")
    assert api.load_appearance_card(name) == "摘要：深色头像\n示例"
    assert await api.refresh_appearance_card(name) == api.load_appearance_line(name) == "深色头像"
    await api.refresh_all_appearance_cards()
    assert not api.format_look_identity_note(name, light, allow_card_fallback=False)
    return [api.trusted_dhashes(name), api.format_look_identity_note(name, light)]


async def observe(loader):
    from gsuid_core.ai_core.persona import Persona, store
    from gsuid_core.ai_core.persona.config import PersonaConfigManager, rewrite_config_bytes_with_deployment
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
        from service_settings import management_scope
        from port_errors import Unsupported

        with management_scope(writable=False):
            for call in (lambda: store.drop_source(a), lambda: store.write_source(a, record),
                         lambda: manager.set_scope(a, "disabled"), lambda: manager.delete_persona_config(a),
                         lambda: manager.assign_target_to_persona(a, "r", is_private=True)):
                with TestCase().assertRaises(Unsupported):
                    call()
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


async def exercise(side, worker):
    sys.addaudithook(offline)
    work = Path.cwd()
    if side == "native":
        sys.path.insert(0, str(work))
        return await observe(False)
    sys.path.insert(0, str(worker))
    from plugin_runtime import PluginRuntime
    from sayu_compat import install
    from service_settings import management_scope

    data = work / "data"
    install("PersonaProbe", "", data)
    runtime = PluginRuntime(data)
    runtime.install(work, "PersonaProbe")
    try:
        with management_scope(writable=True):
            return await observe(True)
    finally:
        await runtime.stop()


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
