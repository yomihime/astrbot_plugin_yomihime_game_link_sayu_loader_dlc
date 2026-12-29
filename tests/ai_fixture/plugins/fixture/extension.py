"""A plugin-defined kit exercises the public GsCore extension surface."""

from gsuid_core.ai_core import hooks, kits, register
from gsuid_core.ai_core.models import ToolBase


class ReportKit(kits.AgentKit):
    def register(self):
        for name in self.owns_tools:
            register.get_registered_tools().setdefault("fixture", {})[name] = sample_tools()[name]

        @hooks.on_agent_hook(hooks.AgentHookPoint.COMPOSE_CONTEXT, kit_id=self.kit_id)
        async def fill(ctx):
            ctx.set_context_block("mood", self.display_name)

        @hooks.on_agent_hook(hooks.AgentHookPoint.AFTER_CONTEXT, kit_id=self.kit_id)
        async def add_hint(ctx):
            ctx.append_user_hint("插件提示")


def sample_tools():
    return {
        "chart": ToolBase("chart", "每日图表", "fixture", None, capability_domain="数据报告",
                          covers=["销售", "库存"], aliases=["销量趋势"]),
        "inventory": ToolBase("inventory", "库存报表", "fixture", None, capability_domain="仓库",
                              covers=["库存", "进货"], aliases=["到货"]),
    }
