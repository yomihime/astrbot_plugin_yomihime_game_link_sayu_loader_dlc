"""Offline differential for owner-specific journals, relationships and managed personas."""

import argparse
import ast
import asyncio
from contextlib import asynccontextmanager, chdir
from dataclasses import asdict
import json
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import registry
from sqlmodel import Field, SQLModel

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from sayu_build.ai import package as ai_assets  # noqa: E402
from sayu_build.ai.journal import source  # noqa: E402
from sayu_build.ai.journal_prompts import templates  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402
from contracts.storage.orm_retention_contract import raises  # noqa: E402

KEY = ("101", "a", "pilot")
PREFIX = "gsuid_core.ai_core."
CARD = "Identity: Pilot\nStyle: Friendly.\nTone Markers: Hey, yep"


def reference(name):
    if name not in ai_assets.DIGESTS:
        return source(name)
    return ai_assets.verified_source(ai_assets.REFERENCE, "gsuid_core/ai_core/" + name,
                                     ai_assets.DIGESTS[name])


@asynccontextmanager
async def oracle(root):
    """Use native method bodies against separate SQLite and markdown fixtures."""
    from gsuid_core import pool
    from gsuid_core.ai_core import journal, resource
    from gsuid_core.utils.database import base_models

    db = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(db, expire_on_commit=False)
    mapping = registry()

    class Base(SQLModel, registry=mapping):
        id: int = Field(default=None, primary_key=True)
        bot_id: str
        user_id: str

    def transaction(fn):
        async def wrapped(cls, *args, **kwargs):
            async with maker() as session:
                result = await fn(cls, session, *args, **kwargs)
                await session.commit()
                return result
        return wrapped

    def local(fn):
        async def wrapped(*args, **kwargs):
            return fn(*args, **kwargs)
        return wrapped

    def load(name):
        path = name.replace(".", "/") + ".py"
        module = ModuleType(PREFIX + name)
        module.__package__ = module.__name__.rpartition(".")[0]
        sys.modules[module.__name__] = module
        tree = ast.parse(reference(path))
        if name == "database.models":
            index = next(i for i, n in enumerate(tree.body) if getattr(n, "name", "") == "UserFavorability")
            tree.body = tree.body[:index + 1]
        elif name == "journal.dream":
            # Only the lossless archive parser is needed, never the scheduler.
            tree = ast.parse(ai_assets._declarations(reference(path), """
from __future__ import annotations
import json, re
from dataclasses import dataclass
from typing import TypedDict, List, Sequence
from gsuid_core.pool import to_thread
from .storage import _tz_dt, _is_user_shard, _append_jsonl_sync
from .sanitizer import truncate_at_boundary
""", """_ARCHIVE_KEY_RE ArchiveRecord read_journal_archive_sync archive_shard_entries _JSON_FENCE_RE
DreamSlots GroundTruthDigest rule_rollover_shard _parse_dream_slots_output"""))
        exec(compile(tree, path, "exec"), vars(module))
        return module

    try:
        with (patch.dict(sys.modules), patch.object(pool, "to_thread", local),
              patch.object(base_models, "BaseModel", Base),
              patch.object(base_models, "with_session", transaction),
              patch.object(base_models, "with_read_session", transaction),
              patch.object(resource, "PROMPT_GROUP_PATH", root / "native-prompts")):
            model = load("database.models").UserFavorability
            async with db.begin() as connection:
                await connection.run_sync(mapping.metadata.create_all)
            for name in ("heartbeat.decision", "scheduled_task.executor", "autonomy.runner", "proactive.speak"):
                module = ModuleType(PREFIX + name)
                vars(module).update(templates(name))
                sys.modules[module.__name__] = module
            load("relationship.signals")
            load("journal.sanitizer")
            storage = load("journal.storage")
            storage.JOURNAL_DIR = root / "native-journals"
            dream = load("journal.dream")
            with patch.object(journal, "storage", storage):
                yield SimpleNamespace(
                    model=model, router=load("classifier.turn_router"),
                    zones=load("relationship.zones"), view=load("relationship.view"),
                    engine=load("relationship.engine"), storage=storage, manager=load("journal.manager"), dream=dream,
                    sanitizer=sys.modules[PREFIX + "journal.sanitizer"], persona=load("persona.resource"),
                    catalog=load("prompt_group.catalog"), prompts=load("prompt_group.store"),
                )
    finally:
        await db.dispose()
        mapping.dispose()


def pure_cases(api):
    result = {}
    for score in (None, -120, -80, -50, -20, -1, 0, 10, 25, 45, 65, 80, 100, 130):
        for master in (False, True):
            view = api.view.view_from_score(score, master, master_title="Boss")
            zones, zone = api.zones, view.zone
            result[score, master] = (asdict(view), view.voice, view.is_quiet_zone, zones.zone_line(zone),
                                     zones.zone_rank(zone), zones.zone_voice(zone), zones.level_name_of(score),
                                     zones.zone_level_name(zone), zones.is_at_least(zone, zones.Zone.CLOSE),
                                     zones.render_relationship_line(score, master))
    for query, wake in (("", ""), ("short?", "mention"), ("Pilot，走吧", "name"), ("another: Pilot", "name"),
                        ("你好", "private"), ("more", "followup"), ("continuation " * 6, "quote_self")):
        for previous in (False, True):
            result[query, previous] = asdict(api.router.structural_route(
                query, wake_kind=wake, persona_names=["Pilot"], prev_turn_used_tools=previous,
            ))
    for text in ("", " hello\nworld ", "今天的任务完成。准备记录。" * 20, "[NO_REPLY]", "tag | group:1"):
        clean = api.sanitizer
        result[text] = (clean.clean_journal_tag(text), clean.truncate_at_boundary(text, max_chars=20),
                        clean.is_rejected_journal_body(text), clean.sanitize_journal_summary(text))
    return result


async def relationships(api):
    model, view = api.model, api.view
    unscored = await view.fetch_relationship(*KEY)
    await model.get_or_create_user_favorability(*KEY, "Pilot")
    zero = await view.fetch_relationship(*KEY)
    assert not unscored.scored and zero.scored and zero.score == 0
    await model.apply_settlement(*KEY, new_score=95, delta=2, reason="test", now_ts=1700000000,
                                 daily_ymd="2023-11-14", daily_gain=2, daily_loss=0,
                                 bump_interaction=True, refresh_positive=True)
    await model.update_dyadic_contract(*KEY, vibe="friendly", callbacks=["books", "games"], distill_count=1)
    actual = await view.fetch_relationship(*KEY)
    assert actual.score == 95 and actual.callbacks == ("books", "games")
    roster, count = await model.list_favorability()
    assert count == 1 and roster[0].user_id == "101" and not model.__table__.c.persona_name.nullable
    speakers = await view.collect_priority_speakers(
        bot_id="a", group_id="room", current_user_id="other", persona_name="pilot",
        history=[SimpleNamespace(user_id="101", user_name="Pilot"), SimpleNamespace(user_id="other", user_name="R")],
    )
    assert {"101", "Pilot", "other", "R"} <= speakers
    outcome = await api.engine.settle_turn(user_id="101", bot_id="a", persona_name="pilot", user_text="Hello?",
                                          intent="问答", effective=True, silenced=False, error=False, reached_model=False)
    assert not outcome.wrote and outcome.view.score == 95
    return asdict(unscored), asdict(zero), asdict(actual), speakers, asdict(outcome)


async def journal_cases(api):
    storage, manager = api.storage, api.manager
    path = manager.get_journal_path("pilot")
    assert path.name == "self.md"
    initial = manager.get_journal_content("pilot")
    for i, (msg, group, user) in enumerate((("First entry", "", ""), ("Blue", "123", ""), ("Red", "456", ""),
                                             ("Notebook", "", "101"), ("Notebook", "", "101"))):
        entry = storage.JournalEntry(1735740000 + i, "2025-01-01", f"11:0{i}", "Note", msg,
                                     handle_id="h1", group_id=group, requested_by=user)
        await manager.record_journal_entry(entry, target_personas=["pilot"])
    content = manager.get_journal_content("pilot")
    assert "First entry" in content and "Notebook" not in content
    doc = manager.get_journal_structured("pilot")
    assert len(doc["group_shards"]) == 2 and len(doc["user_shards"]) == 1
    manager.save_journal_content("pilot", doc["self_content"].replace("First entry", "Edited"),
                                 shard_id=storage.SELF_SHARD_ID)
    assert "Edited" in manager.get_journal_content("pilot")
    group = manager.read_journal_for_context("pilot", current_group_id="123")[0]
    private = manager.read_journal_for_context("pilot", current_user_id="101")[0]
    assert "Red" not in group and "Notebook" not in group and "Blue" not in private
    folder = path.parent / "archives"
    folder.mkdir(exist_ok=True)
    lines = ["invalid", json.dumps(dict(shard="123", date="2025-01-02", entries=["Old"], kind="legacy_self_v1_archive")),
             json.dumps(dict(shard="456", date="2025-01-01", entries=["Other"]))]
    (folder / "2025-01.jsonl").write_text("\n".join(lines) + "\n", encoding="utf8")
    dream = api.dream
    archive_path = await dream.archive_shard_entries(folder, date_str="2025-01-01", shard_id="123",
                                                    kind="daily", entries=[" Daily ", ""], now_ts=1735740000)
    assert archive_path == folder / "2025-01.jsonl"
    slots = dream.rule_rollover_shard(storage.parse_shard_markdown(doc["self_content"]), persona_name="pilot",
                                      sleep_date="2025-01-01", current_month="2025-01",
                                      ground_truth=dream.GroundTruthDigest(memory_highlights=("Books",)))
    assert "Books" in slots["yesterday"]
    parsed = dream._parse_dream_slots_output("result: " + json.dumps(slots))
    assert parsed and parsed["yesterday"] == slots["yesterday"]
    archive = [await manager.read_archived_journal_handle("pilot", "123", key)
               for key in ("2025-01", "2025-01-01", "invalid")]
    assert "Daily" in archive[0] and "Old" not in archive[0] and "Other" not in archive[0] and not archive[-1]
    return (initial, content, doc, group, private, archive, slots, parsed, storage.get_last_compact_ts("pilot"),
            storage.get_all_journal_personas(), manager.get_journal_structured("pilot"))


def prompts(api):
    store = api.prompts
    assert store.sync_default_group() and not store.sync_default_group()
    values = {key: store.render_prompt(None, key, soft="120", segment_hint="one")
              for key in api.catalog.spec_keys()}
    assert len(values) == len(api.catalog.SPECS)
    result = (values, store.create_group("custom"), store.save_group("custom", {"followup": "Hello"}),
              store.list_groups(), api.persona.get_voice_anchor("pilot"), api.persona.get_tone_markers("pilot"))
    assert result[-2]
    return result


async def cases(api):
    return dict(pure=pure_cases(api), relationship=await relationships(api), journal=await journal_cases(api),
                prompts=prompts(api))


async def persona_lifecycle(api):
    from gsuid_core.ai_core import persona
    from gsuid_core.ai_core.interaction_scaffold import build_turn_graph, scaffold_hints_from_graph
    from gsuid_core.ai_core.meme.pack_model import PackStore
    from gsuid_core.ai_core.persona.config_rules import EMPTY_CHANNEL_DEPLOYMENT
    from port_errors import Unsupported

    config = persona.persona_config_manager
    await persona.init_default_personas()
    assert config.set_prompt_group("pilot", "custom")[0]
    assert api.prompts.render_prompt("pilot", "followup") == "Hello"
    graph = build_turn_graph("改成下午3点", persona_name="pilot", is_tome=False, user_type="group",
                             primary_speaker="u1", recent_tool_call=True,
                             recent=[("user", "甲(用户ID:u1)：查提醒"), ("assistant", "明天上午")])
    assert "Hello" in " ".join(scaffold_hints_from_graph(graph, persona_name="pilot"))
    active = config.get_config("pilot")
    for field, value in (("private_scope", "specific"), ("target_users", ["101"]), ("group_scope", "all")):
        assert active.set_config(field, value)
    assert api.manager.resolve_persona_for_group_or_session(group_id="123") == "pilot"
    with patch.object(config, "restore_channel_deployment", return_value=False), raises(Unsupported):
        await persona.copy_persona("pilot")
    assert not (persona.PERSONA_PATH / "pilot2").exists()
    name = await persona.copy_persona("pilot")
    assert name == "pilot2" and await persona.load_persona(name) == CARD
    assert await PackStore.bind_count(name) == 1
    assert config.get_config(name).get_config("group_scope").data == EMPTY_CHANNEL_DEPLOYMENT.group_scope
    assert config.get_config(name).get_config("private_scope").data == EMPTY_CHANNEL_DEPLOYMENT.private_scope
    assert config.get_config(name).get_config("target_users").data == []
    assert api.manager.resolve_persona_for_group_or_session(group_id="123") == "pilot"
    api.prompts.delete_group("custom")
    assert api.prompts.group_name_for_persona("pilot") == api.catalog.DEFAULT_GROUP_NAME
    assert await persona.delete_persona(name)
    assert not await PackStore.bind_count(name) and not await persona.delete_persona(name)
    await persona.save_persona("legacy", CARD)
    config_path = persona.PERSONA_PATH / "legacy" / "config.json"
    config_path.write_text(json.dumps({"voice_anchor": "legacy voice"}), encoding="utf8")
    assert persona.migrate_voice_anchor_from_config("legacy")
    assert not persona.migrate_voice_anchor_from_config("legacy")
    assert persona.get_voice_anchor("legacy") == "legacy voice"
    assert json.loads(config_path.read_text(encoding="utf8")) == {}
    assert await persona.delete_persona("legacy")


async def boundaries(api):
    from gsuid_core.ai_core import journal, persona
    from plugin_bindings import binding_scope
    from port_errors import Unsupported

    with raises(Unsupported):
        journal.get_journal_path("pilot")
    with binding_scope("101", "a", True, preferences=True):
        original = journal.get_journal_path("pilot")
        with raises(Unsupported):
            await asyncio.create_task(journal.record_journal_entry(journal.JournalEntry(0, "", "", "", "bad")))
        with raises(Unsupported):
            await api.model.get_or_create_user_favorability("other", "a", "pilot")
        with raises(Unsupported):
            await api.view.fetch_relationship("101", "b")
        with raises(Unsupported):
            await persona.copy_persona("pilot")
        with raises(Unsupported):
            await persona.delete_persona("pilot")
        with raises(Unsupported):
            api.prompts.create_group("bad")
        with raises(Unsupported):
            await journal.init_journal_scheduler()
        path = journal.get_journal_path("linked")
        # Filesystem policies may forbid creating links. Supply only the
        # link count and exercise the actual read/write guards on a real file.
        path.write_text("unchanged", encoding="utf8")
        original_stat = Path.stat

        def linked_stat(item, **kwargs):
            info = original_stat(item, **kwargs)
            if item == path:
                return SimpleNamespace(st_mode=info.st_mode, st_nlink=2)
            return info

        with patch.object(Path, "stat", linked_stat):
            with raises(Unsupported):
                journal.get_journal_path("linked")
            with raises(Unsupported):
                journal.save_journal_content("linked", "attempt")
        assert path.read_text(encoding="utf8") == "unchanged"
        path.unlink()
    for actor, adapter in (("102", "a"), ("101", "b")):
        with binding_scope(actor, adapter, True, preferences=True):
            assert journal.get_journal_path("pilot") != original
            with raises(Unsupported):
                await api.dream.archive_shard_entries(original.parent / "archives", date_str="2025-01-01",
                                                      shard_id="123", kind="daily", entries=["bad"], now_ts=0)
            assert "Edited" not in journal.get_journal_content("pilot")
            assert not (await api.view.fetch_relationship(actor, adapter, "pilot")).scored
            assert not await api.model.get_scores_for(["101"], adapter, "pilot")
    with binding_scope("101", "a", True):
        assert "Edited" in journal.get_journal_content("pilot")
        with raises(Unsupported):
            journal.save_journal_content("pilot", "bad")
        with raises(Unsupported):
            await api.model.create_user_favorability("101", "a", "unauthorized")


async def run(worker, root, loader_only):
    sys.addaudithook(offline)
    sys.path.insert(0, str(worker))
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from sayu_compat import install
    from service_settings import management_scope

    data = root / "data"
    previous = None
    for reopen in (False, True):
        install("probe", "", data, source_root=root)
        runtime = PluginRuntime(data)
        runtime.install(root, "probe")
        try:
            from gsuid_core.ai_core import classifier, journal, persona, relationship, prompt_group
            from gsuid_core.ai_core.database import UserFavorability
            from gsuid_core.ai_core.journal import storage, sanitizer, dream
            from gsuid_core.ai_core.prompt_group import catalog, store
            from gsuid_core.ai_core.relationship import engine

            api = SimpleNamespace(model=UserFavorability, router=classifier, zones=relationship, view=relationship,
                                  engine=engine, manager=journal, storage=storage, sanitizer=sanitizer, dream=dream,
                                  persona=persona, catalog=catalog, prompts=store)
            assert "userfavorability" not in SQLModel.metadata.tables
            with management_scope(writable=True):
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
            with binding_scope("101", "a", True, preferences=True), management_scope(writable=True):
                if reopen:
                    with raises(Unsupported):
                        previous.manager.get_journal_content("pilot")
                    with raises(Unsupported):
                        await previous.model.get_user_favorability(*KEY)
                    with raises(Unsupported):
                        previous.persona.get_voice_anchor("pilot")
                    with raises(Unsupported):
                        previous.persona.build_persona_prompt
                    assert "Edited" in journal.get_journal_content("pilot")
                    assert (await relationship.fetch_relationship(*KEY)).score == 95
                    assert await persona.load_persona("pilot") == CARD
                    continue
                await persona.save_persona("pilot", CARD)
                for module in (classifier, journal, relationship, persona, prompt_group):
                    if not loader_only:
                        name = module.__name__.removeprefix(PREFIX)
                        tree = ast.parse(reference(name + "/__init__.py"))
                        exported = next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
                                        and getattr(n.targets[0], "id", "") == "__all__")
                        assert module.__all__ == exported
                    for symbol in module.__all__:
                        getattr(module, symbol)
                expected = None
                if not loader_only:
                    async with oracle(root) as original:
                        expected = await cases(original)
                actual = await cases(api)
                if expected is not None:
                    for key, value in expected.items():
                        assert actual[key] == value, key
                await persona_lifecycle(api)
            await boundaries(api)
            previous = api
        finally:
            await runtime.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--loader-only", action="store_true")
    args = parser.parse_args()
    archive = args.worker.resolve()
    args.work.mkdir(parents=True, exist_ok=True)
    with (tempfile.TemporaryDirectory(dir=args.work.resolve()) as folder, chdir(folder),
          patch.object(tempfile, "tempdir", folder)):
        asyncio.run(run(archive, Path(folder), args.loader_only))
    print("Passed private journal, persona, prompt, classifier and relationship checks",
          "(worker only)" if args.loader_only else "(including native comparison)")
