"""Compare offline request attribution, retry settings and learned provider profiles."""

from dataclasses import asdict, dataclass
from importlib.util import find_spec
from pathlib import Path
import sys
from types import SimpleNamespace

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


def probes(script="tests/contracts/ai/ai_wire_contract.py"):
    return (
        ("ai_core.request_effort", script, (
            "EffortCapture effort_expects_thinking effort_capture take_request_effort "
            "wire_thinking_effort is_generation_body capture_model_request_effort"
        )),
        ("ai_core.configs.openai_wire", script, (
            "OpenAIWireFacts clear_openai_wire_facts openai_wire_key get_openai_wire_facts "
            "openai_profile_for_model revise_openai_attempt"
        )),
        ("ai_core.configs.anthropic_wire", script, (
            "AnthropicWireFacts anthropic_wire_key anthropic_profile_for_model revise_anthropic_attempt"
        )),
    )


async def capture():
    from httpx2 import Request
    from gsuid_core.ai_core import request_effort as effort

    bodies = [
        {"reasoning_effort": "high"},
        {"messages": [], "reasoning_effort": "off", "reasoning": {"effort": "low"}},
        {"model": "fixture", "input": "", "reasoning": {"effort": "medium"}},
        {"contents": [], "generation_config": {"thinking_config": {"thinking_budget": 0}}},
        {"contents": [], "generationConfig": {"thinkingConfig": {"thinkingLevel": "high"}}},
        {"messages": [], "thinking": {"type": "enabled", "budget_tokens": 2048}},
        {"messages": [], "output_config": {"effort": "max"}},
        {"messages": []},
    ]
    rows = []
    with effort.effort_capture() as outer:
        for body in bodies:
            with effort.effort_capture() as slot:
                assert isinstance(slot, effort.EffortCapture)
                request = Request("POST", "https://fixture.invalid", json=body)
                await effort.capture_model_request_effort(request)
                token = effort.wire_thinking_effort(body)
                seen = effort.is_generation_body(body)
                result = effort.take_request_effort(slot)
                assert result == (seen, token if seen else None)
                await effort.capture_model_request_effort(request)
                assert effort.take_request_effort(slot) == (False, None)
                rows.append((token, effort.effort_expects_thinking(token), result))
        await effort.capture_model_request_effort(Request("POST", "https://fixture.invalid", content=b"{"))
        assert not outer.seen
    return rows


@dataclass
class Parameters:
    thinking: bool | None


async def check(loader):
    from gsuid_core.ai_core.configs import anthropic_wire as ant, openai_wire as oa

    if loader:
        assert not hasattr(oa, "AutoUsageOpenAIChatModel")
        assert not hasattr(oa, "RecoveringOpenAIResponsesModel")
        assert not hasattr(ant, "RecoveringAnthropicModel")
    sdk = find_spec("pydantic_ai") is not None
    if sdk:
        from pydantic_ai.exceptions import ModelHTTPError
        from pydantic_ai.models import ModelRequestParameters
    else:
        ModelHTTPError, ModelRequestParameters = SimpleNamespace, Parameters

    def error(text, status=400):
        return ModelHTTPError(status_code=status, model_name="fixture", body={"error": [{"message": text}]})

    base, name = " HTTPS://Fixture.Invalid/v1/ ", "FIXTURE"
    key = oa.openai_wire_key(base, name)
    alias = ant.anthropic_wire_key("Anthropic.Fixture")
    assert alias == name.lower()
    oa.clear_openai_wire_facts()
    overlay = oa.openai_profile_for_model(*key)
    anthropic = ant.anthropic_profile_for_model(alias)
    default = {}
    assert overlay(default) is default and anthropic(default) is default
    settings = dict(thinking=False, openai_reasoning_effort="none", max_tokens=128, extra_body={"keep": True})
    params = ModelRequestParameters(thinking=False)
    assert oa.revise_openai_attempt(base, name, error("strict tool", 429), settings, params) is None
    assert oa.revise_openai_attempt(base, name, error("strictly invalid tool"), settings, params) is None
    attempts = []
    for message in ("invalid reasoning_effort: none", "unsupported parameter reasoning_effort",
                    "unknown field max_completion_tokens", "unknown field max_tokens", "invalid function.strict"):
        revised, new_params = oa.revise_openai_attempt(base, name, error(message), settings, params)
        attempts.append((revised, new_params.thinking, asdict(oa.get_openai_wire_facts(*key))))
    assert settings["max_tokens"] == 128 and params.thinking is False
    assert oa.revise_openai_attempt(base, name, error("invalid function.strict"), settings, params) is None
    assert oa.get_openai_wire_facts("other", name) == oa.OpenAIWireFacts()

    msg = error("thinking.type.enabled requires adaptive, bound to a different conversation, temperature not supported")
    revised = ant.revise_anthropic_attempt("Anthropic.Fixture", msg, {"temperature": 0.4})
    assert revised["anthropic_thinking"]["block_binding"]["prefix_mismatch_behavior"] == "drop_block"
    assert ant.revise_anthropic_attempt(alias, msg, None) is None
    assert ant.AnthropicWireFacts().adaptive is False
    if sdk:
        profiles = [overlay(default), anthropic(default)]
    else:
        from port_errors import Unsupported
        for apply in (overlay, anthropic):
            try:
                apply(default)
            except Unsupported:
                continue
            raise AssertionError("overlay silently accepted missing SDK")
        profiles = "sdk unavailable"
    oa.clear_openai_wire_facts()
    assert overlay(default) is default
    return dict(capture=await capture(), attempts=attempts, anthropic=revised, profiles=profiles)


async def exercise(side, worker):
    sys.addaudithook(offline)
    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
        return await check(False)
    sys.path.insert(0, str(worker))
    from plugin_runtime import PluginRuntime
    from sayu_compat import install

    data = Path.cwd() / "data"
    install("fixture", "", data)
    runtime = PluginRuntime(data)
    runtime.install(Path.cwd(), "fixture")
    try:
        return await check(True)
    finally:
        await runtime.stop()


if __name__ == "__main__":
    compare(__file__, exercise, __doc__, optional={"profiles": ("pydantic_ai", "sdk unavailable")})
