"""One plugin imported in both disabled-AI runtimes."""

import asyncio

from gsuid_core.ai_core.agent_node import (
    AgentNode,
    register_agent_node,
    register_tool_pack,
)
from gsuid_core.ai_core.capability_agents import CapabilityAgentProfile, register_capability_agent
from gsuid_core.ai_core.trigger_bridge import ai_return
from gsuid_core.models import Message
from gsuid_core.sv import SV


sv = SV("Local capabilities")
register_tool_pack("reports", ["chart", "summary", "chart"])
node = AgentNode(
    node_id="reports", display_name="Reports", prompt="Daily report",
    tool_packs=["reports"], match_keywords=["report", "code"],
)
register_agent_node(node)


def declare_profiles():
    legacy = CapabilityAgentProfile(
        "daily", "Daily", "assemble a report", "Review the data",
        ["daily brief"], tool_names=["summary"], tool_query="report", max_tokens=9,
    )
    register_capability_agent(legacy)
    legacy.tool_names.clear()
    register_capability_agent(AgentNode("archive", "Archive", "Save the report", master_only=True))


@sv.on_command("sample", to_ai="Collect the requested report")
async def sample(bot, ev):
    ai_return("first " + ev.text)
    await asyncio.sleep(0)
    await bot.send([Message("text", bot.bot_self_id), ev.text, Message("at", "local")])
    ai_return("second " + ev.text)
    await bot.reply("reply")
    await bot.send_option(reply="choices", option_list=["ignored"])
    assert await bot.receive_resp(reply="prompt") is None
