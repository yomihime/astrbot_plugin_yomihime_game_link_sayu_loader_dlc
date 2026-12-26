"""Compare local tool discovery, scopes and activation with isolated GsCore."""

import argparse
import asyncio
from contextlib import contextmanager
import gc
from hashlib import sha256
import importlib.util
import inspect
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
import warnings

sys.path.insert(0, str(Path(__file__).resolve().parent))
from current_reference import COMMIT, REFERENCE, copy_reference  # noqa: E402
from native_contract import offline  # noqa: E402


def probes(script="scripts/ai_discovery_contract.py"):
    return (
        ("ai_core.buildin_tools.dynamic_tool_discovery", script, (
            "find_tools capability_map nodes_with_keyword_hit visible_offered_names get_capability_gaps"
        )),
        ("ai_core.buildin_tools.find_tools_rank", script, (
            "RankedHit FindToolsPlan FindToolsPlan.has_dedicated FindToolsPlan.is_empty "
            "FindToolsPlan.loadable_tool_names FindToolsPlan.fingerprint agent_is_dedicated "
            "classify_callable_tool build_find_tools_plan format_find_tools_plan need_matches_node_text "
            "need_matches_tool_text tool_brief covers_from_trigger_keywords common_keyword_stems"
        )),
        ("ai_core.agent_run.tools", script, (
            "should_skip_tool_search is_group_send_extra pick_turn_seed_names complete_kernel_family_names "
            "stabilize_session_tool_names tools_by_names build_core_tools effective_tool_recall_threshold "
            "TurnAssemblyPreview TurnSeedRecall recall_turn_seeds select_turn_hint_names preview_main_turn_assembly"
        )),
        ("ai_core.rag.tools", script, (
            "effective_caller_pm tool_allowed_for_user_pm trigger_keyword_hits pin_trigger_keyword_hits "
            "align_seeds_to_context_plugin expand_tools_to_families collect_domain_tools get_main_agent_tools "
            "search_tools search_tools_with_entity_routing search_tools_by_domain"
        )),
        ("ai_core.mcp.node_profile", script, "mcp_hint_allowed_for_turn"),
    )


@contextmanager
def native_registry_helpers():
    """Load the native synchronous predicates while leaving searches AI-off.

    The native import hook shadows even synchronous predicates with truthy
    coroutine objects. The unmodified disabled entry is checked separately.
    """
    from gsuid_core.ai_core import rag
    from gsuid_core.ai_core.rag import tools as shell

    spec = importlib.util.spec_from_file_location(
        "gsuid_core.ai_core.rag._registry", Path.cwd() / "gsuid_core/ai_core/rag/tools.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert not inspect.iscoroutinefunction(module.tool_allowed_for_user_pm)
    assert inspect.iscoroutinefunction(shell.tool_allowed_for_user_pm)
    # Use the actual shell functions for the three search calls. No embeddings,
    # search results or registry entries are manufactured by this harness.
    for name in ("search_tools", "search_tools_by_domain", "search_tools_with_entity_routing"):
        setattr(module, name, getattr(shell, name))
    with patch.dict(sys.modules, {"gsuid_core.ai_core.rag.tools": module}), patch.object(rag, "tools", module):
        yield


def context(pm=2, *, sdk=True, visible=True, offered=()):
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.models import Event

    event = Event(user_type="direct", user_id="fixture", bot_id="example", user_pm=pm)
    deps = ToolContext(ev=event, allow_user_outbound=False, extra={
        "visible": visible, "history": [], "exposed_tool_names": list(offered),
    })
    if sdk:
        from pydantic_ai import RunContext
        from pydantic_ai.usage import RunUsage

        return RunContext(deps=deps, model=None, usage=RunUsage())
    return SimpleNamespace(deps=deps)


async def disabled(loader, sdk):
    from gsuid_core.ai_core import rag
    from gsuid_core.ai_core.buildin_tools import find_tools
    from gsuid_core.ai_core.gate import is_ai_enabled
    from gsuid_core.ai_core.rag import tools as search

    assert not is_ai_enabled()
    assert await rag.search_tools("库存") == []
    assert await search.search_tools_by_domain("库存增减") == []
    assert await search.search_tools_with_entity_routing("库存", "库存", 2) == []
    assert await search.get_main_agent_tools() is None
    assert all(p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD)
               for p in inspect.signature(search.get_main_agent_tools).parameters.values())
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        ctx = context(sdk=sdk)
        answer = await find_tools(ctx, "fixture_stock")
        assert ctx.deps.dynamic_tool_names == ({"fixture_stock"} if sdk else set())
        if sdk and not loader:
            # Isolate the upstream async-predicate bug. The corresponding
            # Loader denial is tested against synchronous predicates below.
            restrained = context(6)
            await find_tools(restrained, "fixture_stock")
            assert restrained.deps.dynamic_tool_names == {"fixture_stock"}
        # Capture any reference cycles from the upstream coroutine bug while
        # the warning assertion is still in effect.
        gc.collect()
        skipped = any("never awaited" in str(w.message) for w in caught)
        # WarningMessage.source can itself keep an unawaited parent alive.
        caught.clear()
    if loader:
        assert not skipped
    elif sdk:
        assert skipped, "the pinned native shell behavior has changed"
    return answer


def rank_cases(node):
    from gsuid_core.ai_core.buildin_tools import find_tools_rank as rank

    trigger = rank.covers_from_trigger_keywords(("cc", "盘点审核", "审计查询"), ["盘点审核"])
    assert trigger == ["盘点审核", "审计查询"]
    assert rank.need_matches_node_text(
        "盘点审核", when_to_use=node.when_to_use, display_name=node.display_name,
        keywords=node.match_keywords, covers=trigger,
    )
    assert rank.need_matches_tool_text("现在盘点审核", "", trigger)
    assert rank.agent_is_dedicated(node.node_id)
    assert rank.classify_callable_tool(
        name=node.node_id, category="common", plugin=node.plugin, hide_from_main=False, exclusive=set()
    ) == "dedicated"
    hit = rank.RankedHit(node.node_id, rank.tool_brief(covers=trigger, description="审计"))
    plan = rank.build_find_tools_plan(dedicated_agents=[hit, hit], dedicated_tools=[], generic_agents=[],
                                      generic_tools=[])
    assert isinstance(plan, rank.FindToolsPlan) and plan.has_dedicated() and not plan.is_empty()
    assert not plan.loadable_tool_names() and plan.fingerprint() == ["agent:" + node.node_id]
    return dict(stems=rank.common_keyword_stems(["审计查询", "审计流程"]), text=rank.format_find_tools_plan(plan))


async def basics(sdk):
    from gsuid_core.ai_core import agent_node
    from gsuid_core.ai_core.agent_run import tools as turn
    from gsuid_core.ai_core.buildin_tools import dynamic_tool_discovery as discovery
    from gsuid_core.ai_core.mcp.node_profile import mcp_hint_allowed_for_turn

    node = agent_node.AgentNode("reviewer", "审核", "库存", plugin="fixture",
                                when_to_use="盘点审核", match_keywords=["盘点审核"])
    agent_node.register_agent_node(node)
    assert node.node_id in discovery.nodes_with_keyword_hit("盘点审核")
    ctx = context(sdk=sdk)
    entry = await discovery.find_tools(ctx, "盘点审核")
    assert "reviewer" in entry and not ctx.deps.dynamic_tool_names
    catalog = await discovery.capability_map(ctx, "all", "reviewer")
    assert "reviewer" in catalog
    assert turn.should_skip_tool_search(in_flight_short=False, is_group=True,
                                        followup_detected=False, has_active_task=False,
                                        has_media=False, call_to_self=False)
    assert not turn.is_group_send_extra("find_tools")
    assert await mcp_hint_allowed_for_turn("local", "库存", bot_id="", user_id="")
    threshold = turn.effective_tool_recall_threshold()
    assert 0 < threshold <= 1
    assert await discovery.visible_offered_names(ctx, ["unknown"]) == []
    return dict(ranking=rank_cases(node), catalog=catalog, node=entry, threshold=threshold)


def names(items):
    return [item.name for item in items]


async def registry(rows):
    from gsuid_core.ai_core import agent_node
    from gsuid_core.ai_core.agent_node.tool_scope import ToolScope
    from gsuid_core.ai_core.agent_run import tools as turn
    from gsuid_core.ai_core.rag import tools as search

    stock, history, audit = rows
    tools = [item.tool for item in rows]
    pack = agent_node.resolve_pack_tool_names(["fixture_inventory"])
    assert pack == [stock.name, history.name]
    assert search.effective_caller_pm(None) is None
    assert search.effective_caller_pm(context(6).deps.ev, {1: context(2).deps.ev}) == 2
    assert search.tool_allowed_for_user_pm(stock, 2) and not search.tool_allowed_for_user_pm(stock, 6)
    denied = ToolScope.from_spec(["*", "!fixture"])
    assert not search.trigger_keyword_hits("查询库存明细", scope=denied)
    assert names(search.trigger_keyword_hits("查询库存明细", user_pm=2)) == [history.name]
    pinned = search.pin_trigger_keyword_hits("库存明细", tools, user_pm=2)
    assert names(pinned) == [history.name, stock.name, audit.name]
    aligned = await search.align_seeds_to_context_plugin(pinned, "fixture", "库存明细")
    assert aligned == pinned
    assert not await search.align_seeds_to_context_plugin(pinned, "fixture", "库存明细", scope=denied)
    families = search.expand_tools_to_families([stock.tool, stock.tool, audit.tool])
    assert set(names(families)) == set(names(rows))
    seeds, count = search.collect_domain_tools("库存增减", [history.tool, audit.tool], user_pm=2)
    assert count == 2 and names(seeds) == names(rows)
    assert search.collect_domain_tools("库存增减", tools, user_pm=6) == ([], 0)
    assert search.collect_domain_tools("库存增减", tools, scope=denied) == ([], 0)
    assert turn.pick_turn_seed_names([stock.tool], tools, exclusive={audit.name}) == [history.name]
    assert turn.complete_kernel_family_names([stock.name], exclusive=set()) == pack
    assert turn.stabilize_session_tool_names([stock.name], names(rows), exclusive={audit.name}, ceiling=2) == pack
    assert turn.tools_by_names(pack, [history.tool]) == tools[:2]
    core, core_names = await turn.build_core_tools([stock.tool], persona_name=None,
                                                    frozen_core=False, interactive=True)
    assert names(core) == pack and core_names == set(pack)
    assert await turn.select_turn_hint_names(
        [], [stock.tool], tools, query="库存", bot_id="example", user_id="fixture", user_pm=2,
    ) == ([stock.name], [history.name])
    recall = await turn.recall_turn_seeds(
        search_query="库存明细", route_text="库存明细", utterance="库存明细", background="",
        limit=3, exclude_names=set(), scope=ToolScope.from_spec(None), user_pm=2,
    )
    assert isinstance(recall, turn.TurnSeedRecall) and not recall.found
    assert names(recall.seeds) == [history.name]
    preview = await turn.preview_main_turn_assembly("库存明细", user_pm=2)
    assert isinstance(preview, turn.TurnAssemblyPreview) and preview.hinted == [history.name]
    assert not (await turn.preview_main_turn_assembly("库存明细", user_pm=6)).hinted
    return dict(families=names(families), core=names(core), seeds=names(seeds),
                limit=preview.recall_limit, hinted=preview.hinted, main=names(await turn.get_main_agent_tools()))


async def activation(rows):
    from gsuid_core.ai_core.agent_node.tool_scope import ToolScope
    from gsuid_core.ai_core.buildin_tools import call_tool, find_tools
    from gsuid_core.ai_core.buildin_tools.dynamic_tool_discovery import (
        capability_map, get_capability_gaps, visible_offered_names,
    )
    from gsuid_core.ai_core.entity_index import ALIAS_PLUGIN_EXTRA_KEY

    stock, history, audit = rows
    ctx = context(offered=[history.name])
    assert await visible_offered_names(ctx, names(rows)) == names(rows)
    assert not await visible_offered_names(context(visible=False), names(rows))
    denied = await call_tool(ctx, stock.name, {"change": 4})
    assert not ctx.deps.extra["history"] and denied
    first = await find_tools(ctx, stock.name)
    assert ctx.deps.dynamic_tool_names == {stock.name} and "change" in first
    assert await call_tool(ctx, stock.name, {"change": 4}) == "4"
    assert await call_tool(ctx, history.name) == "4"
    assert ctx.deps.extra["history"] == [4]
    repeat = [await find_tools(ctx, stock.name) for _ in range(5)]
    assert "停止" in repeat[-1] and ctx.deps.extra["history"] == [4]
    aliases = context()
    aliases.deps.extra[ALIAS_PLUGIN_EXTRA_KEY] = "fixture"
    alias = await find_tools(aliases, stock.name)
    assert aliases.deps.dynamic_tool_names == {stock.name}
    offered = context(offered=[history.name])
    visible = await find_tools(offered, "库存明细")
    assert offered.deps.dynamic_tool_names == {history.name}
    blocked = context()
    blocked.deps.blocked_tool_names.add(stock.name)
    scoped = context()
    scoped.deps.tool_scope = ToolScope.from_spec(["*", "!fixture"])
    failures = []
    for run in (context(6), context(visible=False), blocked, scoped):
        failure = await find_tools(run, stock.name)
        assert not run.deps.dynamic_tool_names and "change" not in failure
        assert await call_tool(run, stock.name, {"change": 99}) != "99"
        assert not run.deps.extra["history"]
        failures.append(failure)
    assert get_capability_gaps(1)[0] == (stock.name, 4)
    folded = context()
    folded.deps.blocked_tool_names.add(audit.name)
    delegated = await find_tools(folded, "盘点审核")
    assert "fixture_reviewer" in delegated and not folded.deps.dynamic_tool_names
    catalog = await capability_map(ctx, "domain", "库存")
    assert stock.name in catalog and history.name in catalog and audit.name not in catalog
    return dict(first=first, repeat=repeat, visible=visible, alias=alias, denials=failures, catalog=catalog,
                delegated=delegated,
                gaps=get_capability_gaps(), history=ctx.deps.extra["history"])


async def paired(sdk, rows):
    result = {"basic": await basics(sdk)}
    if sdk:
        result.update(registry=await registry(rows), calls=await activation(rows))
    return result


async def boundaries(runtime, sdk):
    from port_errors import Unsupported
    from plugin_ai.conversation import current
    from plugin_bindings import binding_scope
    from gsuid_core.ai_core import agent_node, register
    from gsuid_core.ai_core.buildin_tools.dynamic_tool_discovery import find_tools, get_capability_gaps

    with binding_scope("fixture", "example", True, writable=True):
        assert not get_capability_gaps()
        await find_tools(context(sdk=sdk), "private query")
        assert get_capability_gaps() == [("private query", 1)]

        async def gaps():
            return get_capability_gaps()

        assert await current().start(gaps()) == [("private query", 1)]
        try:
            await asyncio.create_task(gaps())
        except Unsupported:
            pass
        else:
            raise AssertionError("foreign task acquired discovery history")
        event = context(sdk=sdk).deps.ev
        with runtime.orm.history.delivery(event):
            assert not get_capability_gaps()
            await find_tools(context(sdk=sdk), "turn only")
            assert get_capability_gaps() == [("turn only", 1)]
        assert get_capability_gaps() == [("private query", 1)]
    with binding_scope("other", "example", True, writable=True):
        assert not get_capability_gaps()
    assert ("private query", 1) not in get_capability_gaps()
    if sdk:
        async def denied():
            raise Unsupported("tool visibility permission denied")

        offered = context(offered=["fixture_stock"])
        offered.deps.extra["suspend"] = denied
        try:
            await find_tools(offered, "库存增减")
        except Unsupported:
            assert not offered.deps.dynamic_tool_names
        else:
            raise AssertionError("unsupported visibility check granted access")
        ctx = context()
        ctx.deps.extra["suspend"] = runtime.stop
        try:
            await find_tools(ctx, "fixture_stock")
        except Unsupported:
            assert not ctx.deps.dynamic_tool_names
        else:
            raise AssertionError("tool activation resumed after retirement")
    else:
        await runtime.stop()
    for operation in (get_capability_gaps, register.get_all_tools, agent_node.list_static_packs):
        try:
            operation()
        except Unsupported:
            continue
        raise AssertionError("stale registry remained callable")


async def observe(kind, archive, sdk):
    sys.addaudithook(offline)
    sys.path.insert(0, str(archive if kind == "loader" else Path.cwd()))
    sys.path.insert(1, str(Path(__file__).resolve().parents[1] / "tests" / "ai_fixture" / "plugins" / "fixture"))
    runtime = None
    if kind == "loader":
        from plugin_runtime import PluginRuntime
        from sayu_compat import install

        data = Path.cwd() / "data"
        install("fixture", "", data)
        runtime = PluginRuntime(data)
        runtime.install(Path.cwd(), "fixture")
    try:
        rows = []
        if sdk:
            import discovery

            rows = discovery.install()
        off = await disabled(kind == "loader", sdk)
        if kind == "native":
            with native_registry_helpers():
                report = await paired(sdk, rows)
        else:
            report = await paired(sdk, rows)
            if not sdk:
                assert "pydantic_ai" not in sys.modules
            await boundaries(runtime, sdk)
        return dict(disabled=off, **report)
    finally:
        if runtime:
            await runtime.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--child", choices=("native", "loader"))
    parser.add_argument("--sdk-tools", action="store_true")
    args = parser.parse_args()
    archive = args.archive.resolve()
    digest = sha256(archive.read_bytes()).hexdigest()
    if digest != args.archive_sha256:
        parser.error("archive hash mismatch")
    if args.child:
        report = asyncio.run(observe(args.child, archive, args.sdk_tools))
    else:
        report = {"reference": COMMIT, "worker_sha256": digest}
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            copy_reference(args.reference.resolve(), root / "native")
            (root / "loader").mkdir()
            for kind, exe in (("native", sys.executable), ("loader", args.loader_python.resolve())):
                output = root / (kind + ".json")
                subprocess.run(
                    [str(exe), "-IB", "-X", "utf8", __file__, "--child", kind, "--archive", str(archive),
                     "--archive-sha256", digest, "--output", str(output), *(["--sdk-tools"] if args.sdk_tools else [])],
                    cwd=root / kind, check=True, timeout=120,
                )
                report[kind] = json.loads(output.read_bytes())
        for section, value in report["native"].items():
            assert value == report["loader"][section], section
    args.output.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True), encoding="utf-8")


if __name__ == "__main__":
    main()
