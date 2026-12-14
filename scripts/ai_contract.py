"""Compare plugin resource paths, disabled AI declarations and public string helpers."""

import argparse
import asyncio
from contextlib import nullcontext
from dataclasses import asdict, fields
import hashlib
import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from build_local import worker_archive  # noqa: E402
from current_reference import COMMIT as REFERENCE_COMMIT, REFERENCE, copy_reference  # noqa: E402
from native_contract import offline  # noqa: E402


def model_settings():
    from gsuid_core.ai_core.configs import models, provider_config_manager as providers, task_kinds as tasks
    from gsuid_core.ai_core.configs.ai_config import ai_config

    name = "fixture"
    kind = tasks.AITaskKind(name, "fixture", "local", "plugin", "low")
    tasks.register_ai_task_kind(kind)
    assert tasks.get_ai_task_kind(name) is kind
    fast = tasks.AITaskKind(name, "new", "local", "plugin", "high", fast=True)
    assert tasks.register_ai_task_kind(fast) is fast and tasks.is_fast_task_kind(name)
    assert [k for k in tasks.list_ai_task_kinds() if k.id == name] == [fast]
    configs = {}
    for provider in ("openai", "anthropic", "gemini"):
        key = models.format_provider_config_name(provider, name)
        assert models.parse_provider_config_name(key) == (provider, name)
        assert providers.is_provider_type(provider)
        config = providers.get_provider_config(provider, name)
        assert config.set_config("model_name", "local-example")
        assert config.set_config("max_concurrency", 3)
        assert models.provider_config_exists(key)
        assert models.get_model_config_by_full_name(key) is config
        configs[provider] = [providers.list_available_provider_configs(provider),
                             models.get_max_concurrency_for_config(key)]
    assert not models.provider_config_exists("openai++../fixture")
    try:
        models.parse_provider_config_name("unknown++demo")
    except ValueError as error:
        rejected = str(error)
    else:
        raise AssertionError("unknown provider accepted")
    assert ai_config.set_config("high_level_provider_config_name", "openai++fixture")
    assert ai_config.set_config("low_level_provider_config_name", "gemini++fixture")
    assert models.save_task_model_overrides({
        "capability_agent": models.TaskModelOverride("anthropic++fixture", "gemini++fixture"),
        "capability_agent:nested": models.TaskModelOverride("openai++missing", ""),
        name: models.TaskModelOverride("@low", "ignored"),
    })
    nested = tasks.capability_agent_task_kind("nested")
    routes = [asdict(models.resolve_task_route("high", task)) for task in (None, name, nested)]
    assert routes[-1]["inherited_from"] == tasks.parent_task_kind(nested) == "capability_agent"
    assert models.get_provider_for_task("high", name) == "gemini"
    assert models.get_2nd_config_name_for_task("low", nested) == "gemini++fixture"
    config = models.get_model_config_for_task("low", nested)
    digest = models.get_model_fingerprint_for_task("low", nested)
    assert config.set_config("model_name", "second-example")
    assert digest != models.get_model_fingerprint_for_task("low", nested)
    pos = models.TaskGraphPos(3, 5)
    node = models.TaskGraphHubNode("head", "fixture", "gemini++fixture", "high", pos)
    graph = models.TaskModelGraph((node,), {"chat": "head"}, ("scope",), {name: pos})
    assert models.save_task_model_graph(graph)
    saved = models.get_task_model_graph()
    assert saved.nodes[0].primary == "openai++fixture"
    models.sync_saved_graph_slot("high", "gemini++fixture")
    changed = models.get_task_model_graph()
    assert not changed.nodes[0].secondary
    assert models.save_task_model_graph(None) and models.get_task_model_graph() is None
    return dict(
        name=models.normalize_provider_config_name("fixture"), rejected=rejected,
        kinds=[k.id for k in tasks.list_ai_task_kinds()], providers=configs,
        routes=routes, refs=models.list_active_provider_config_refs("gemini++fixture"),
        graph=asdict(saved), changed=asdict(changed),
        levels=[models.to_thinking_level(s) for s in ("enable", "disable", "auto", "adaptive", "low", "max")],
        methods=[models.to_request_method(s) for s in ("chat_completions", "responses", "invalid")],
        base=models.normalize_gemini_base_url(models.GEMINI_OFFICIAL_BASE_URL + "/"),
    )


async def observe(kind, archive):
    sys.addaudithook(offline)
    if kind == "native":
        sys.path.insert(0, str(Path.cwd()))
    else:
        sys.path.insert(0, str(archive))
        from plugin_runtime import PluginRuntime
        from sayu_compat import install

        data = Path.cwd() / "data"
        install("fixture", "", data)
        runtime = PluginRuntime(data)
        runtime.install(Path.cwd(), "fixture")
        from service_settings import management_scope
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.models import KnowledgePoint, ImageEntity, ToolContext
    from gsuid_core.ai_core import register
    from gsuid_core.ai_core import resource
    from gsuid_core.data_store import AI_CORE_PATH
    from gsuid_core.utils.api.mys.tools import md5, random_hex, random_text
    from gsuid_core.ai_core.rag import query_knowledge
    from gsuid_core.ai_core.rag.knowledge import sync_knowledge

    flag = ai_config.get_config("enable")
    assert flag.data is False
    with management_scope(writable=True) if kind == "loader" else nullcontext():
        settings = model_settings()
    calls = []

    async def original(ctx: ToolContext, key: str):
        calls.append(key)
        return ctx.extra[key]

    direct = register.ai_tools(original)
    configured = register.ai_tools(
        category="common", context_tags=["fixture"], capability_domain="local"
    )(original)
    assert direct is original and configured is original
    entity = KnowledgePoint(
        id="fixture", plugin="fixture", title="Example", content="test", tags=[]
    )
    item = ImageEntity(
        id="picture",
        plugin="fixture",
        path="fixture.png",
        tags=[],
        content="test",
        source="fixture",
        _hash=None,
    )
    registry = [
        register.ai_entity(entity),
        register.ai_image(item),
        register.ai_alias("one", "alias"),
        register.ai_alias("two", ["alias"], scope="fixture"),
    ]
    answer = await configured(ToolContext(extra={"key": "read"}), "key")
    paths = {
        name: [value.relative_to(AI_CORE_PATH).as_posix(), value.is_dir()]
        for name, value in vars(resource).items()
        if isinstance(value, Path) and name != "AI_CORE_PATH"
    }
    memory_db = Path(resource.MEM_DB_URL)
    assert len(paths) == 16 and all(item[1] for item in paths.values())
    assert memory_db.parent == resource.MEM_PATH and not memory_db.exists()
    random.seed(29)
    helpers = [random_hex(n) for n in (0, 1, 6, 8)]
    helpers += [random_text(n) for n in (0, 8, 36)]
    try:
        random_text(37)
    except ValueError as exc:
        helpers.append(type(exc).__name__)
    helpers.append(md5("空目录"))
    observation = {
        "model_settings": settings,
        "resource_directories": paths,
        "relative_paths": [
            resource.relative_session_log_path(resource.AI_SESSION_LOGS_PATH / "fixture" / "session.json"),
            resource.relative_session_log_path("nested/owner/example.json"),
        ],
        "memory_db": memory_db.relative_to(AI_CORE_PATH).as_posix(),
        "mys_helpers": helpers,
        "flag": [flag.title, flag.desc, flag.data],
        "context_fields": [f.name for f in fields(ToolContext)],
        "registry_calls": registry,
        "entity": entity,
        "image": item,
        "calls": calls,
        "result": answer,
        "entity_count": len(register._ENTITIES),
        "image_count": len(register._IMAGE_ENTITIES),
        "tools": sorted(register.get_all_tools()),
        "scoped_aliases": register.get_aliases_for_scope("fixture"),
        "sync": await sync_knowledge(),
        "query": await query_knowledge("example", limit=2, plugin_filter=["fixture"]),
    }
    if kind == "loader":
        from importlib import import_module

        from gsuid_core.ai_core.configs import models, task_kinds
        from port_errors import Unsupported

        try:
            models.save_task_model_overrides({})
        except Unsupported:
            pass
        else:
            raise AssertionError("configuration write outside management scope")
        await runtime.stop()
        for action in (task_kinds.list_ai_task_kinds, models.get_task_model_graph):
            try:
                action()
            except Unsupported:
                continue
            raise AssertionError("retired AI registry accessible")
        next_data = Path.cwd() / "next-data"
        install("fixture", "", next_data)
        next_resources = import_module("gsuid_core.ai_core.resource")
        assert next_resources is not resource
        for name in paths:
            first = getattr(resource, name)
            second = getattr(next_resources, name)
            assert first.is_relative_to(data) and second.is_relative_to(next_data)
            assert first.relative_to(data) == second.relative_to(next_data)
    return observation


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument(
        "--reference", type=Path, default=REFERENCE
    )
    parser.add_argument("--child", choices=("loader", "native"))
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--archive-sha256")
    args = parser.parse_args()
    if args.child:
        result = asyncio.run(observe(args.child, args.archive))
    else:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manifest = copy_reference(args.reference.resolve(), root / "native")
            (root / "loader").mkdir()
            if args.archive:
                archive = args.archive.resolve()
                if hashlib.sha256(archive.read_bytes()).hexdigest() != args.archive_sha256:
                    parser.error("worker archive does not match the supplied SHA-256")
            else:
                archive = root / "worker.pyz"
                archive.write_bytes(
                    worker_archive(
                        json.loads((ROOT / "profiles/lock.json").read_bytes())["waves"]
                    )
                )
            result = {
                "reference": REFERENCE_COMMIT,
                "manifest": manifest,
                "worker_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            }
            for kind, exe in (
                ("native", sys.executable),
                ("loader", args.loader_python.resolve()),
            ):
                output = root / (kind + ".json")
                subprocess.run(
                    [
                        str(exe),
                        "-IB",
                        "-X",
                        "utf8",
                        __file__,
                        "--child",
                        kind,
                        "--archive",
                        str(archive),
                        "--output",
                        str(output),
                    ],
                    cwd=root / kind,
                    check=True,
                    timeout=90,
                )
                result[kind] = json.loads(output.read_bytes())
    args.output.write_text(
        json.dumps(result, indent=2, ensure_ascii=False), encoding="utf8"
    )
    if not args.child and result["native"] != result["loader"]:
        raise SystemExit("disabled native and Loader observations differ")


if __name__ == "__main__":
    main()
