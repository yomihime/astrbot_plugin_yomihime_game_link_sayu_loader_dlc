"""The import-time create_agent pattern from the GsCore plugin guide."""

from gsuid_core.ai_core.gate import AIDisabledError
from gsuid_core.ai_core.gs_agent import GsCoreAIAgent, create_agent


try:
    summarizer = create_agent(system_prompt="只返回摘要", max_tokens=500)
except AIDisabledError as error:
    disabled = (error.capability, str(error))
else:
    raise AssertionError("unconfigured plugin obtained a model")


class LocalModel:
    def __init__(self):
        self.calls = 0

    async def request(self, *args, **kwargs):
        self.calls += 1
        raise AssertionError("the disabled gate invoked a provider")


def local_agent(model):
    return GsCoreAIAgent(openai_chat_model=model, system_prompt="只返回摘要", max_tokens=500,
                         session_id="fixture-agent", create_by="Fixture", max_iterations=2,
                         task_level="low", wall_clock_budget=15, dynamic_tools=False, max_history=10)
