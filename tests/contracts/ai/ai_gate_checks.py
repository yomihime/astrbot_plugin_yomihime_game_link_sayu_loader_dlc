"""Disabled inference, local routing and turn-scoped AI helpers."""

import asyncio
from dataclasses import asdict
import re
from types import SimpleNamespace


def provider_checks(name):
    from gsuid_core.ai_core.configs import models, provider_config_manager as providers, request_headers as headers
    from gsuid_core.ai_core.mcp.transport import DEFAULT_MCP_PATH, normalize_mcp_path
    from gsuid_core.ai_core.rag.embedding.openai import OpenAIEmbeddingProvider

    assert providers.PROVIDER_CONFIG_SEPARATOR == models.PROVIDER_CONFIG_SEPARATOR == "++"
    config = providers.get_provider_config("vertex", name)
    assert config.set_config("session_id_header", "x-session-id")
    assert headers.read_session_id_header(name, "vertex") == "x-session-id"
    assert headers.read_session_id_header("../other", "vertex") == ""
    assert headers.is_valid_header_name("Authorization")
    assert not headers.is_valid_session_header_name("Authorization")
    assert headers.validate_session_id_header("X-Synthetic") is None
    assert headers.validate_session_id_header("X-Bad\nHeader")
    assert headers.is_valid_session_header_name("X-Synthetic")
    assert re.fullmatch(r"ses_[0-9a-f]{32}", headers.new_session_affinity_id())
    assert headers.format_session_header_value(" local ") == "local"
    merged = headers.merge_extra_headers({"User-Agent": "old"}, None, {"USER-agent": " local ", "X-Test": "one"})
    normalized = headers.normalize_google_genai_headers(merged)
    assert normalized == {"user-agent": "local", "X-Test": "one"}
    assert config.set_config("auth_mode", "service_account")
    vertex = models.get_vertex_config_by_name(name)
    assert isinstance(vertex, models.VertexConfig) and vertex.auth_mode == "service_account"
    assert not vertex.api_key and not vertex.service_account_json
    assert not models.normalize_vertex_base_url(models.VERTEX_OFFICIAL_BASE_URL + "/v1beta1/")
    assert normalize_mcp_path(" api/local/ ") == "/api/local"
    assert normalize_mcp_path("") == DEFAULT_MCP_PATH
    provider = OpenAIEmbeddingProvider("https://example.invalid/Local/?q=1", "", "Fixture", dimension=64)
    assert provider.model_identifier == "openai:https://example.invalid/local:fixture"
    return dict(
        vertex=asdict(vertex), headers=normalized, client=headers.CLIENT_USER_AGENT,
        choices=providers.SESSION_ID_HEADER_OPTIONS, path=DEFAULT_MCP_PATH, identity=provider.model_identifier,
        endpoint=provider.base_url, model=provider.model_name,
        url=models.normalize_vertex_base_url("https://example.invalid/Vertex/V1alpha/"),
    )


def turn_filters():
    from gsuid_core.ai_core.agent_run.support import is_unbacked_fake_done
    from gsuid_core.ai_core.control import lines, policy_ring
    from gsuid_core.ai_core.memory import privacy

    text = "[群:room] 甲(用户ID:uid_1)：收到"
    assert privacy.has_standard_speaker_header([text])
    assert privacy.is_human_dialogue_line(text)
    assert privacy.is_assistant_dialogue_line("[群:room] assistant: user: nested")
    assert not privacy.is_human_dialogue_line("user: nested", allow_legacy_role=False)
    assert not privacy.group_watermark_ok("", 1, 2)
    state = SimpleNamespace(tool_names=["local"], effectual_mutate=False, pending_async_delivery=False)
    claims = [is_unbacked_fake_done(state, sentence) for sentence in (
        "好的，已经帮你取消提醒", "已经帮你取消提醒了吗？", "他说已经帮你取消提醒",
    )]
    state.effectual_mutate = True
    claims.append(is_unbacked_fake_done(state, "已经帮你取消提醒"))
    assert claims == [True, False, False, False]
    ids = ["img_abcdef", "img_123456"]
    hint = lines.format_rm_resource_hint("image", ids + ids)
    assert lines.extract_rm_image_ids_from_hint(hint) == tuple(ids)
    assert not lines.extract_rm_image_ids_from_hint(ids[0])
    correction = policy_ring.delivery_image_unsent_directive(ids, already_sent_text=True)
    return dict(
        hint=hint, pending=lines.delivery_image_unsent_observation(ids, already_sent_text=False),
        correction=asdict(correction), claims=claims, cleaned=policy_ring.sanitize_outbound_locally("  正文  "),
    )


async def gate_checks():
    from gsuid_core.ai_core import gate
    from gsuid_core.ai_core.command_aside import capture, runner
    from gsuid_core.ai_core.rag.embedding.factory import get_embedding_provider
    from gsuid_core.ai_core.rag.embedding.openai import OpenAIEmbeddingProvider

    assert not gate.is_ai_enabled()
    assert gate.is_module_loaded(gate.__name__) and not gate.is_module_loaded("not_a_loaded_fixture")
    denied = []
    provider = OpenAIEmbeddingProvider("https://example.invalid", "", "fixture", dimension=64)
    for operation in (lambda: gate.require_ai_enabled("embedding"), get_embedding_provider,
                      lambda: provider.embed_sync([]), lambda: provider.embed_single_sync(""),
                      lambda: provider.embed_image_sync([])):
        try:
            operation()
        except gate.AIDisabledError as exc:
            denied.append([exc.capability, str(exc)])
        else:
            raise AssertionError("disabled AI gate allowed embedding initialization")
    for operation, value in ((provider.embed, []), (provider.embed_single, ""), (provider.embed_image, [])):
        try:
            await operation(value)
        except gate.AIDisabledError as exc:
            denied.append([exc.capability, str(exc)])
        else:
            raise AssertionError("disabled AI gate allowed asynchronous embedding")
    assert all(row == denied[0] for row in denied) and denied[0][0] == "embedding"

    async def report():
        await asyncio.sleep(0)
        return capture.current_command_key()

    async def failed():
        assert capture.current_command_key() == "inner"
        raise ValueError("fixture")

    trigger = SimpleNamespace(func=report, sv=SimpleNamespace(self_plugin_name="fixture"))
    key = capture.trigger_command_key(trigger)
    assert key == runner.trigger_command_key(trigger) and key.startswith("fixture:")
    assert not capture.current_command_key()
    token = capture.bind_command_key("outer")
    try:
        values = await asyncio.gather(*(capture.run_with_command_key(report(), k) for k in ("a", "b")))
        assert values == ["a", "b"]
        try:
            await capture.run_with_command_key(failed(), "inner")
        except ValueError:
            assert capture.current_command_key() == "outer"
        else:
            raise AssertionError("command failure swallowed")
    finally:
        capture.reset_command_key(token)
    assert not capture.current_command_key()
    return dict(denied=denied, command=key.partition("#")[0], keys=values, filters=turn_filters())
