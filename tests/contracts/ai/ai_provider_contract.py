"""Compare real provider objects and protected tool calls, with all network I/O denied."""

import asyncio
from contextlib import nullcontext
import json
from pathlib import Path
import sys
from unittest import TestCase
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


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
    from openai import AsyncOpenAI
    from pydantic_ai.messages import ModelRequest, UserPromptPart
    from pydantic_ai.models import ModelRequestParameters
    from pydantic_ai.providers.openai import OpenAIProvider
    from gsuid_core.ai_core.configs.openai_wire import RecoveringOpenAIChatModel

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
    from gsuid_core.ai_core.planning.workspace import is_protected_host_path, validate_raw_path_syntax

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
        from port_errors import Unsupported

        for pooled in (client, normal.client._client, models._shared_model_http_client("gemini", "local")):
            with TestCase().assertRaises(Unsupported):
                await pooled.get("https://provider.invalid")
        with TestCase().assertRaises(Unsupported):
            models._load_vertex_credentials("../outside.json", "local")
        with TestCase().assertRaises(Unsupported):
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
        from port_errors import Unsupported

        with TestCase().assertRaises(Unsupported):
            await models.list_provider_models(provider="openai", base_url=source, api_key="local")
        with TestCase().assertRaises(Unsupported):
            await api.probe_provider_models(data)
    return dict(calls=calls, values=values, copied=copied["model_name"]["data"])


async def tool(loader):
    from pydantic_ai import RunContext
    from pydantic_ai.usage import RunUsage
    from gsuid_core.ai_core.buildin_tools.scheduler import schedule_task
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.models import Event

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
            from port_errors import Unsupported

            with TestCase().assertRaises(Unsupported):
                await asyncio.create_task(call())
            event.user_id = "other"
            with TestCase().assertRaises(Unsupported):
                await call()
    return result


async def exercise(side, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    if side == "native":
        sys.path.insert(0, str(root))
        return dict(models=await prepare(False), providers=await provider_config(False),
                    wire=await local_request(), task=await tool(False))

    sys.path.insert(0, str(worker))
    import game_profile
    import sayu_compat
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from service_settings import management_scope

    assert game_profile.OFFLINE and game_profile.LOCAL_AI_TOOLS
    data = root / "data"
    sayu_compat.install(game_profile.PACKAGE, "", data, source_root=root, runtime_mode="package")
    runtime = PluginRuntime(data)
    runtime.install(root, game_profile.PACKAGE)
    try:
        with management_scope(writable=True):
            result = await prepare(True)
            providers = await provider_config(True)
            from gsuid_core.ai_core.configs import models
        wire = await local_request()
        task = await tool(True)
    finally:
        await runtime.stop()
    assert not models._MODEL_HTTP_CLIENTS and not models._MODEL_HTTPX2_CLIENTS
    with TestCase().assertRaises(Unsupported):
        models.get_model_for_task("high")
    return dict(models=result, providers=providers, wire=wire, task=task)


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
