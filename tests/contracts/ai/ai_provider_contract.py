"""Local model selection, provider requests, retry settings and learned wire profiles."""

import asyncio
import json
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from contracts.ai.fixtures import installed, select_side
from contracts.support.worker_cases import denied, denied_call, refused


def probes(script="tests/contracts/ai/ai_provider_contract.py::ai_wire"):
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


def configure(provider, name, **settings):
    from gsuid_core.ai_core.configs.provider_config_manager import provider_manager

    config = provider_manager(provider).get_config("local")
    values = dict(api_key=["fixture"], model_name=name, model_effort="high", **settings)
    for key, value in values.items():
        assert config.set_config(key, value)
    return config


async def local_request():
    """Supply only the upstream HTTP response. Exercise the actual model and SDK."""
    import httpx2
    from gsuid_core.ai_core.configs.openai_wire import RecoveringOpenAIChatModel
    from openai import AsyncOpenAI
    from pydantic_ai.messages import ModelRequest, UserPromptPart
    from pydantic_ai.models import ModelRequestParameters
    from pydantic_ai.providers.openai import OpenAIProvider

    calls = []

    async def reply(request):
        body = json.loads(request.content)
        calls.append([request.method, request.url.path, body["model"], body["messages"]])
        return httpx2.Response(
            200,
            json={
                "id": "local",
                "object": "chat.completion",
                "model": body["model"],
                "created": 1,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ready"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
            },
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(reply), trust_env=False) as http:
        client = AsyncOpenAI(http_client=http, base_url="https://provider.invalid/v1", api_key="fixture")
        model = RecoveringOpenAIChatModel("local", provider=OpenAIProvider(openai_client=client))
        settings, params = model.prepare_request(None, ModelRequestParameters())
        response = await model.request([ModelRequest(parts=[UserPromptPart("status")])], settings, params)
        assert len(calls) == 1 and response.parts[0].content == "ready"
        return [calls, response.parts[0].content, response.usage.input_tokens, response.usage.output_tokens]


async def prepare(loader):
    from gsuid_core.ai_core.configs import models
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.gate import AIDisabledError
    from gsuid_core.ai_core.planning.workspace import (
        is_protected_host_path,
        validate_raw_path_syntax,
    )

    assert ai_config.set_config("enable", True)
    assert ai_config.set_config("high_level_provider_config_name", "openai++local")
    oa = configure("openai", "o3-mini", request_method="chat_completions", usage_stats_mode="auto")
    configure("anthropic", "claude-sonnet-4-5")
    configure("gemini", "gemini-2.5-flash")
    configure("vertex", "gemini-2.5-flash", auth_mode="api_key")

    def describe(model):
        return [
            type(model).__name__,
            model.system,
            model.model_name,
            dict(model.settings or {}),
            bool(model.profile.get("supports_thinking")),
        ]

    normal = models.get_model_for_task("high")
    fast = models.get_model_by_full_name("openai++local", fast=True)
    assert normal.settings["thinking"] == "high" and fast.settings["thinking"] == "low"
    result = [describe(normal), describe(fast)]
    assert normal.client._client is fast.client._client
    assert oa.set_config("usage_stats_mode", "cumulative")
    result.append(describe(models.get_openai_model_by_name("local")))
    assert oa.set_config("request_method", "responses")
    result.append(describe(models.get_openai_model_by_name("local")))
    for provider in ("anthropic", "gemini", "vertex"):
        result.append(describe(models.get_model_by_full_name(provider + "++local", fast=True)))
    before = models.get_model_fingerprint_for_task("high")
    assert models.reset_shared_model_http_client_by_full_name("openai++local")
    assert not models.reset_shared_model_http_client("openai", "local")
    assert before != models.get_model_fingerprint_for_task("high")
    client = models._shared_model_httpx2_client("openai", "local")
    assert normal.client._client is not client
    assert validate_raw_path_syntax("notes/report.json") == ""
    assert validate_raw_path_syntax("report.txt:stream")
    assert is_protected_host_path(Path.cwd() / "vertex_config" / "file.json")
    if loader:
        for pooled in (client, normal.client._client, models._shared_model_http_client("gemini", "local")):
            with refused():
                await pooled.get("https://provider.invalid")
        denied_call(lambda: models._load_vertex_credentials("../outside.json", "local"))
        with refused():
            models._build_vertex_provider(
                auth_mode="service_account",
                api_key="",
                project="",
                location="global",
                credentials=None,
                base_url="",
                pool_name="local",
            )
    assert ai_config.set_config("enable", False)
    with TestCase().assertRaises(AIDisabledError) as error:
        models.get_model_for_task("high")
    assert error.exception.capability == "llm_model"
    assert ai_config.set_config("enable", True)
    return result


async def provider_config(loader):
    """Exercise the plugin's own provider directory. Replace only network responses."""
    import httpx2
    from google.genai.models import AsyncModels
    from gsuid_core.ai_core.configs import models
    from gsuid_core.webconsole import provider_config_api as api

    name = "ProbeLocal"
    assert (await api.get_provider_presets())["data"]["presets"]
    assert (await api.create_default_config("openai", name))["status"] == 0
    assert (await api.create_or_update_config("openai", name, {
        "config": {"session_id_header": "Authorization"},
    }))["status"] == 1
    source = "https://fixture.invalid/v1"
    assert (await api.create_or_update_config("openai", name, {
        "config": {"model_name": "fixture-model", "api_key": ["local"], "base_url": source},
    }))["status"] == 0
    assert (await api.copy_config("openai", name, {"new_name": "Second"}))["status"] == 0
    copied = (await api.get_config_detail("openai", "Second"))["data"]["config"]
    assert copied["model_name"]["data"] == "fixture-model"
    assert (await api.get_task_config("high"))["data"]["current_config"] == "openai++local"
    assert (await api.delete_config("openai", "local"))["status"] == 1
    assert (await api.delete_config("openai", "Second"))["status"] == 0
    assert (await api.get_config_detail("openai", "Second"))["status"] == 1
    assert (await api.get_config_options("openai"))["status"] == 0
    assert (await api.get_provider_list())["status"] == 0
    assert (await api.get_all_configs())["status"] == 0

    calls = []

    async def response(client, request, **kwargs):
        assert not client.follow_redirects and request.method == "GET"
        assert request.url.host == "fixture.invalid"
        assert request.headers.get("authorization", "").removeprefix("Bearer ") == "local" or any(
            request.headers.get(key) == "local" for key in ("x-api-key", "x-goog-api-key")
        )
        calls.append([request.method, request.url.path, list(request.url.params.items())])
        return httpx2.Response(200, request=request, json={
            "data": [{"name": "model"}, {"id": "model"}, {"id": "other"}],
            "models": [{"name": "models/gemini"}, {"name": "models/gemini"}],
        })

    class PublisherPage:
        page = ()

        def __init__(self):
            from types import SimpleNamespace

            self.page = [SimpleNamespace(name="publishers/google/models/" + name)
                         for name in ("embed", "gemini-v", "embed")]

        async def next_page(self):
            raise IndexError

    async def publisher(client, *, config):
        assert config.query_base and config.page_size == 100
        calls.append(["publisher", config.page_size])
        return PublisherPage()

    values = {}
    with patch.object(httpx2.AsyncClient, "send", response), patch.object(AsyncModels, "list", publisher):
        for provider in ("openai", "anthropic", "gemini"):
            data = api.ProviderModelsProbeRequest(provider=provider, base_url=source, api_key=["local"])
            result = await api.probe_provider_models(data)
            assert result["status"] == 0
            values[provider] = result["data"]["models"]
            assert values[provider] == (["gemini"] if provider == "gemini" else ["model", "other"])
        values["vertex"] = (await api.probe_vertex_models(api.VertexProbeRequest(api_key="local")))["data"]["models"]
        assert values["vertex"] == ["gemini-v", "embed"]
        assert len(calls) == 4
        with TestCase().assertRaises(ValueError):
            await models.list_provider_models(provider="openai", base_url=source + "?extra=1", api_key="local")
        assert len(calls) == 4
    if loader:
        await denied(lambda: models.list_provider_models(provider="openai", base_url=source, api_key="local"))
        await denied(lambda: api.probe_provider_models(data))
    return dict(calls=calls, values=values, copied=copied["model_name"]["data"])


async def tool(loader):
    from gsuid_core.ai_core.buildin_tools.scheduler import schedule_task
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.models import Event
    from pydantic_ai import RunContext
    from pydantic_ai.usage import RunUsage

    event = Event("local", "receiver", "message", "direct", None, "reader", {}, 6)
    ctx = RunContext(deps=ToolContext(bot=None, ev=event), model=None, usage=RunUsage())

    async def call():
        return await schedule_task(
            ctx, mode="once", task_prompt="task", weekdays_only=True, run_time="2037-05-08 09:00:00"
        )

    if loader:
        from plugin_bindings import binding_scope

    with binding_scope("reader", "local", True, preferences=True) if loader else nullcontext():
        result = await call()
        if loader:
            await denied(lambda: asyncio.create_task(call()))
            event.user_id = "other"
            await denied(lambda: call())
    return result


async def capture():
    from gsuid_core.ai_core import request_effort as effort
    from httpx2 import Request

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


async def check_wire(loader):
    from gsuid_core.ai_core.configs import anthropic_wire as ant
    from gsuid_core.ai_core.configs import openai_wire as oa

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
    for message, status in (("strict tool", 429), ("strictly invalid tool", 400)):
        assert oa.revise_openai_attempt(base, name, error(message, status), settings, params) is None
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
        for apply in (overlay, anthropic):
            denied_call(apply, default)
        profiles = "sdk unavailable"
    oa.clear_openai_wire_facts()
    assert overlay(default) is default
    return dict(capture=await capture(), attempts=attempts, anthropic=revised, profiles=profiles)


OPTIONAL_BY_CASE = {"ai_wire": {"profiles": ("pydantic_ai", "sdk unavailable")}}


async def exercise_provider(side, worker):
    if select_side(side, worker):
        return dict(models=await prepare(False), providers=await provider_config(False),
                    wire=await local_request(), task=await tool(False))

    import game_profile
    from service_settings import management_scope

    assert game_profile.OFFLINE and game_profile.LOCAL_AI_TOOLS
    async with installed(game_profile.PACKAGE, source=Path.cwd(), package=True):
        with management_scope(writable=True):
            result = await prepare(True)
            providers = await provider_config(True)
            from gsuid_core.ai_core.configs import models
        wire = await local_request()
        task = await tool(True)
    assert not models._MODEL_HTTP_CLIENTS and not models._MODEL_HTTPX2_CLIENTS
    denied_call(lambda: models.get_model_for_task("high"))
    return dict(models=result, providers=providers, wire=wire, task=task)


async def exercise_wire(side, worker):
    if select_side(side, worker):
        return await check_wire(False)

    async with installed():
        return await check_wire(True)
