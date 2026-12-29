"""Explicitly mounted tool for a single turn. The fixture never instantiates a model."""

from pydantic_ai import RunContext, ToolReturn
from pydantic_ai.tools import Tool

from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools


@ai_tools
async def lookup(ctx: RunContext[ToolContext], count: int, title: str = "report"):
    """Return a local resource for the caller."""
    ev = ctx.deps.ev
    ctx.deps.extra["calls"].append([ctx.tool_name, ev.user_id, ev.at, count, title])
    ev.text = "private to this call"
    return ToolReturn(return_value=f"{title} x{count}", content="local")


async def prepare(ctx, definition):
    return definition if ctx.deps.extra.get("visible") else None


tool = Tool(lookup, takes_ctx=True, prepare=prepare)
