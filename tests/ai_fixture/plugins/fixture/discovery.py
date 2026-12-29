"""Stateful, strictly local tools for discovery and explicit-call contracts."""

from pydantic_ai import RunContext
from pydantic_ai.tools import Tool

from gsuid_core.ai_core import agent_node, register
from gsuid_core.ai_core.models import ToolBase, ToolContext


async def prepare(ctx, definition):
    if ctx.deps.extra.get("suspend"):
        await ctx.deps.extra["suspend"]()
    return definition if ctx.deps.extra.get("visible") else None


async def fixture_stock(ctx: RunContext[ToolContext], change: int) -> str:
    """Adjust the current run's inventory and return its new total."""
    history = ctx.deps.extra["history"]
    history.append(change)
    return str(sum(history))


async def fixture_history(ctx: RunContext[ToolContext]) -> str:
    """List the current run's inventory changes."""
    return ",".join(map(str, ctx.deps.extra["history"]))


async def fixture_audit(ctx: RunContext[ToolContext]) -> str:
    """Count inventory changes."""
    return str(len(ctx.deps.extra["history"]))


def install():
    rows = []
    for func, label in (
        (fixture_stock, "库存增减"), (fixture_history, "库存明细"), (fixture_audit, "盘点审核"),
    ):
        tool = Tool(func, takes_ctx=True, prepare=prepare)
        tb = ToolBase(
            tool.name, label, "fixture", tool, category="common",
            capability_domain="审计" if func is fixture_audit else "库存",
            covers=[label], aliases=[f"查询{label}"],
            check_func=lambda ev: (ev.user_pm <= 2, "restricted"), pm_resolver=lambda: 2,
        )
        # AI-off skips decorator registration. The public mapping stays live.
        register.get_registered_tools().setdefault(tb.category, {})[tb.name] = tb
        assert register.find_tool_base(tb.name) is tb
        rows.append(tb)
    agent_node.register_tool_pack("fixture_inventory", [item.name for item in rows[:-1]])
    agent_node.register_tool_pack("fixture_auditing", [rows[-1].name])
    agent_node.register_agent_node(agent_node.AgentNode(
        "fixture_reviewer", "盘点审核", "审核库存", plugin="fixture",
        when_to_use="盘点审核", tool_packs=["fixture_auditing"], match_keywords=["盘点审核"],
    ))
    return rows
