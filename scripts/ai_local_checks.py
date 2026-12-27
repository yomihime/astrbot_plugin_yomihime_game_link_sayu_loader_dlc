"""Shared native and worker observations for local AI declarations and message helpers."""

from dataclasses import asdict
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace
from typing import get_args
from unittest.mock import patch


def probes(script):
    return (
        ("ai_core.gate", script, "AIDisabledError is_ai_enabled is_module_loaded require_ai_enabled"),
        ("webconsole.chat_with_history_api", script, (
            "ChatHistoryTurn ChatWithHistoryRequest http_dynamic_tools _visible_eval_text _load_request_history"
        )),
        ("ai_core.gs_agent", script, (
            "create_agent GsCoreAIAgent GsCoreAIAgent.__init__ GsCoreAIAgent.run GsCoreAIAgent.is_running "
            "GsCoreAIAgent.last_run_sent_visible_reply GsCoreAIAgent.last_run_sent_image "
            "GsCoreAIAgent.last_run_tool_outcomes GsCoreAIAgent.last_run_visible_texts "
            "GsCoreAIAgent.close_session_logger GsCoreAIAgent.get_assembled_capability_domains "
            "GsCoreAIAgent.append_proactive_assistant_turn GsCoreAIAgent.extract_history "
            "GsCoreAIAgent.refresh_model_if_changed GsCoreAIAgent.bind_budget_scope "
            "GsCoreAIAgent.rotate_session_affinity_id"
        )),
        ("ai_core.configs.models", script, "get_model_for_task get_model_by_full_name"),
        ("ai_core.handle_ai", script, "interactive_llm_in_use run_passive_interactive_chat handle_inbox_turn"),
        ("ai_core.inbox.turn", script, "single_turn_from_event current_turn InboxTurn InboxTurn.primary"),
        ("ai_core.inbox.scheduler", script, "TurnOutcome TurnOutcome.reached_model TurnOutcome.error TurnOutcome.answered"),
        ("ai_core.image_understand.understand", script, "understand_image"),
        ("ai_core.capability_agents.runner", script, "run_capability_agent"),
        ("ai_core.buildin_tools.subagent", script, "create_subagent"),
        ("ai_core.buildin_tools.self_info", script, "get_self_info get_self_persona_info read_persona_card update_self_note"),
        ("ai_core.self_cognition", script, "add_self_note get_self_model default_self_ontology ensure_self_ontology"),
        ("ai_core.outbound", script, "write_decision_memo"),
        ("ai_core.cognition.distill", script, "distill_self_note"),
        ("ai_core.memory.observer", script, (
            "observe get_observation_queue ObservationRecord snapshot_pending_records pending_episodes_for_scopes "
            "format_pending_line"
        )),
        ("ai_core.memory.startup", script, "get_ingestion_worker"),
        ("ai_core.memory.retrieval.dual_route", script, "dual_route_retrieve"),
        ("ai_core.memory.retrieval.prompt_render", script, "MemoryContext MemoryContext.to_prompt_text"),
        ("ai_core.persona.persona", script, (
            "Persona Persona.get Persona.exists Persona.files Persona.load_content Persona.save_content "
            "Persona.get_audio_path Persona.get_image_path Persona.get_avatar_path Persona.get_metadata "
            "Persona.save_avatar Persona.save_image Persona.save_audio"
        )),
        ("ai_core.persona.models", script, "PersonaFiles PersonaMetadata PersonaMetadata.to_dict"),
        ("ai_core.persona.resource", script, (
            "save_persona load_persona get_persona_metadata get_persona_avatar_path get_persona_image_path "
            "get_persona_audio_path list_available_personas"
        )),
        ("ai_core.persona.config", script, (
            "persona_config_manager PersonaConfigManager.get_all_configs PersonaConfigManager.get_persona_config_dict "
            "PersonaConfigManager.set_chat_style PersonaConfigManager.set_keywords "
            "PersonaConfigManager.get_persona_for_session PersonaConfigManager.set_enabled_tools "
            "PersonaConfigManager.set_capability_agents"
        )),
        ("ai_core.persona.settings", script, "persona_name_from_event"),
        ("ai_core.persona.processor", script, "build_persona_prompt"),
        ("ai_core.meme.pack_model", script, "mount_default_pack DEFAULT_PACK_ID AiMemePack AiPersonaMemeBind"),
        ("ai_core.command_aside.capture", script, (
            "bind_command_key reset_command_key current_command_key run_with_command_key trigger_command_key"
        )),
        ("ai_core.command_aside.runner", script, "trigger_command_key"),
        ("ai_core.configs.models", script, (
            "VertexConfig get_vertex_config_by_name normalize_vertex_base_url VERTEX_OFFICIAL_BASE_URL"
        )),
        ("ai_core.configs.provider_config_manager", script, "PROVIDER_CONFIG_SEPARATOR SESSION_ID_HEADER_OPTIONS"),
        ("ai_core.configs.provider_presets", script, "PROVIDER_PRESETS list_provider_presets"),
        ("ai_core.configs.attribution", script, (
            "AttributionRequest CallAttribution register_attribution_resolver unregister_attribution_resolver "
            "get_attribution_resolver hash_end_user_id split_provider_config_name read_forward_config "
            "default_attribution default_end_user_id resolve_attribution_headers resolve_attribution_settings"
        )),
        ("ai_core.configs.request_headers", script, (
            "CLIENT_USER_AGENT is_valid_header_name validate_session_id_header is_valid_session_header_name "
            "new_session_affinity_id format_session_header_value read_session_id_header merge_extra_headers "
            "normalize_google_genai_headers resolve_model_request_settings"
        )),
        ("ai_core.control.lines", script, (
            "format_rm_resource_hint extract_rm_image_ids_from_hint delivery_image_unsent_observation"
        )),
        ("ai_core.control.policy_ring", script, "delivery_image_unsent_directive sanitize_outbound_locally"),
        ("ai_core.agent_run.support", script, "is_unbacked_fake_done"),
        ("ai_core.mcp.transport", script, "DEFAULT_MCP_PATH normalize_mcp_path McpServerStatus"),
        ("ai_core.mcp.config_manager", script, "suggest_shared_env_keys"),
        ("ai_core.mcp.mcp_presets", script, "MCP_PRESETS"),
        ("ai_core.mcp.credential_store", script, "mask_token_tail sanitize_creds looks_suspicious_token"),
        ("ai_core.rag.chunking", script, (
            "current_max_input_tokens embed_char_budget EMBED_CHAR_BUDGET MIN_CHUNK_SIZE EmbedPiece "
            "EmbedPiece.body EmbedPiece.embed_text embed_prefix shrink_prefix chunk_method_hash should_skip_rebuild "
            "logical_chunk_ids stored_hash_uniform keep_ids_after_rebuild chunk_body pieces_for_embed "
            "document_bodies split_text chunker_stamp"
        )),
        ("ai_core.rag.tool_lexical", script, (
            "has_cjk tokenize tokenize_tools ToolBM25Index ToolBM25Index.__init__ ToolBM25Index.rebuild "
            "ToolBM25Index.size ToolBM25Index.scores rebuild_index ensure_index lexical_scores rrf_fuse"
        )),
        ("ai_core.rag.sparse", script, "sparse_embed_batch sparse_embed_batch_async sparse_embed_single"),
        ("ai_core.rag.qmodels", script, "SparseVector SparseVector.indices SparseVector.values"),
        ("ai_core.rag.shell", script, "ai_enabled SHELL_MODULES"),
        ("ai_core.entity_index", script, (
            "EntityRef EntityRef.canonical_for EntityRef.is_ambiguous register_entity_surface lookup_surface "
            "find_entities_in_text format_alias_bindings PluginLock sole_background_plugin lock_plugin "
            "plugins_in_text get_entity_index"
        )),
        ("ai_core.agent_node.semantic_routing", script, (
            "build_node_retrieval_text aggregate_node_covers sync_agent_nodes semantic_match_nodes"
        )),
        ("ai_core.kits", script, "load_enabled_kits unload_all_kits"),
        ("ai_core.kits.base", script, "AgentKit KIT_SLOTS slot_of is_known_slot"),
        ("ai_core.kits.registry", script, (
            "KitSlotError list_kits get_kit kits_for_slot register_agent_kit enable_kit occupants_of clear_kits "
            "disable_kit disable_slot"
        )),
        ("ai_core.kits.compose", script, "compose_dynamic_context"),
        ("ai_core.hooks.dispatch", script, "hooks_enabled"),
        ("ai_core.hooks.registry", script, "hook_count hooks_for on_agent_hook"),
        ("ai_core.hooks.models", script, (
            "HookCapabilityError AgentHookContext.set_context_block AgentHookContext.append_user_hint "
            "AgentHookContext.ensure_tools AgentHookContext.drop_tools"
        )),
        ("ai_core.rag.embedding.factory", script, "get_embedding_provider"),
        ("ai_core.rag.embedding.openai", script, (
            "OpenAIEmbeddingProvider OpenAIEmbeddingProvider.model_identifier OpenAIEmbeddingProvider.model_name "
            "OpenAIEmbeddingProvider.base_url OpenAIEmbeddingProvider.embed_sync OpenAIEmbeddingProvider.embed "
            "OpenAIEmbeddingProvider.embed_single OpenAIEmbeddingProvider.embed_single_sync "
            "OpenAIEmbeddingProvider.embed_image OpenAIEmbeddingProvider.embed_image_sync"
        )),
        ("ai_core.interaction_scaffold", script, (
            "extract_message_body extract_speaker_id list_speaker_ids recent_history_texts has_recent_tool_call "
            "is_manage_ellipsis_form is_pure_stop_ellipsis detect_ellipsis_followup references_task_management "
            "is_persistent_style_rule count_style_pushes is_addressed_to_self build_tool_search_query "
            "TurnGraph TurnGraph.is_group TurnGraph.needs_task_tools TurnGraph.wants_tool_search build_turn_graph "
            "admit_pre_router allow_group_speak scaffold_hints_from_graph message_has_media_handles"
        )),
        ("ai_core.agent_errors", script, (
            "is_agent_error_text strip_framework_user_leaks classify_error_type sanitize_error_for_user "
            "ERROR_RESULT_PREFIX ERROR_CONTENT_REJECTED ERROR_TIMEOUT_TEXT NO_RESULT_TEXT"
        )),
        ("ai_core.const", script, "ERROR_QUOTA_EXHAUSTED FOLLOWUP_MAXLEN_DEFAULT"),
        ("ai_core.tool_safety", script, (
            "format_tool_execute_error build_tool_safety_capability WIRE_TOOLS_SNAPSHOTS_KEY"
        )),
        ("ai_core.persona.settings", script, "default_phrase get_persona_setting get_master_title"),
        ("ai_core.prompt_group.render", script, (
            "render_text format_template_to_mustache unfold_wrapped_lines join_prompt_parts join_around_card "
            "strip_embedded_answer_contract strip_hard_cap_clause split_json_output_contract strip_leading_rule "
            "prefix_closing_rule"
        )),
        ("ai_core.register", script, (
            "execute_guarded_tool run_tool_check_func find_tool_base get_registered_tools "
            "main_persona_roster_ok format_capability_family_overview get_family_members "
            "unregister_tool unregister_tools_of_plugin add_manual_knowledge update_manual_knowledge "
            "delete_manual_knowledge get_manual_entities get_manual_entity get_image_entities get_image_entity "
            "unregister_entities_of_plugin ai_tools ai_entity ai_image ai_skill ai_alias get_aliases_for_scope "
            "is_core_only_category get_all_tools get_tools_by_capability_domain"
        )),
        ("ai_core.models", script, (
            "ToolBase ToolBase.effective_pm ToolBase.retrieval_text ManualKnowledgeBase ManualKnowledgeUpdate"
        )),
        ("ai_core.evidence.capture", script, (
            "EvidenceMark reset_evidence_mark take_evidence_mark current_evidence_mark"
        )),
        ("ai_core.tool_health", script, "is_tool_frozen frozen_tool_reply get_tool_health_snapshot"),
        ("ai_core.tool_risk", script, (
            "event_is_master node_requires_master refuse_master_only_node check_high_risk_operator "
            "check_pm high_risk_block visible_to_master_operator strip_high_risk_tools"
        )),
        ("ai_core.buildin_tools.call_tool", script, (
            "call_tool is_call_tool_allowed bind_run_context_caller format_compact_tool_schema "
            "format_compact_tool_schema_from_tool EPHEMERAL_TOOLS_EXTRA_KEY"
        )),
        ("ai_core.buildin_tools.visibility", script, (
            "context_has_url context_has_video visible_to_admin visible_when_timeline_query "
            "mark_find_tools_recalled find_tools_recalled"
        )),
        ("ai_core.buildin_tools.get_time", script, "_get_current_date get_current_date"),
        ("ai_core.buildin_tools.chart_svg", script, (
            "chart_spec_to_svg register_chart_svg render_chart_spec resolve_chart_placeholders"
        )),
        ("ai_core.delivery", script, (
            "handle_tool_result mention_names_in_text mention_names_from_event rewrite_nickname_mentions "
            "pack_outbound_bubbles normalize_meme_query extract_pure_meme_query"
        )),
        ("ai_core.outbound", script, (
            "normalize_mention_token is_mention_id iter_mentions sub_mentions strip_mention_tags rewrite_cq_at "
            "topic_from_extra remember_outbound_topic proactive_directed_target"
        )),
        ("ai_core.utils", script, "sanitize_display_name"),
        ("ai_core.control.outbound_detectors", script, "inspect_outbound_ooc ooc_rule_for build_ooc_warning"),
        ("ai_core.control.directive", script, "GateDecision GateResult reason_text"),
        ("ai_core.control.policy_ring", script, "evaluate_speech_ring run_outbound_gate evaluate_ooc_gate"),
        ("ai_core.output_gate", script, (
            "begin_response_batch pre_send_gate mark_ooc_reminded ooc_reminder_delivered set_fused is_fused"
        )),
        ("ai_core.agent_run.speech_policy", script, (
            "SpeechContext resolve_speech_policy evaluate_speech_policy note_user_replied "
            "note_async_dispatch_user turn_needs_async_ack"
        )),
        ("ai_core.mcp.pii", script, "mask_pii pii_hits apply_context_mask"),
        ("ai_core.mcp.server", script, (
            "register_mcp_token_verifier unregister_mcp_token_verifier register_mcp_event_enricher "
            "unregister_mcp_event_enricher register_mcp_export_filter unregister_mcp_export_filter "
            "get_mcp_exported_tool_count get_mcp_trigger_count"
        )),
        ("ai_core.control", script, (
            "CONTROL_ENVELOPE_TAG Directive DirectiveKind Evidence Obligation ObligationKind "
            "obligation_satisfied render_control_envelope"
        )),
        ("ai_core.control.directive", script, (
            "Evidence.render Obligation.render Directive.has_obligation obligation_satisfied render_control_envelope"
        )),
        ("ai_core.multimodal", script, (
            "sniff_image_mime guess_image_mime_from_name unwrap_image_url encode_pil_image decode_data_or_base64_uri "
            "bytes_from_inline_image_ref decode_local_or_inline_image_bytes normalize_inline_image bytes_to_data_uri "
            "video_delivery_mode is_gemini_file_uri"
        )),
        ("ai_core.multimodal.gemini_files", script, "GEMINI_FILE_URI_PREFIX is_gemini_file_uri"),
        ("ai_core.multimodal.openai_files", script, (
            "VideoDeliveryMode OpenAIVideoInputFormat OpenAIChatVideoUrlPart video_filename video_delivery_mode "
            "parse_video_part_extra openai_chat_video_url_part"
        )),
        ("ai_core.time_display", script, "display_tz to_display display_now"),
        ("ai_core.control.lines", script, "recurring_delivery_root_line APPROVAL_RESUME_PREFIX approval_resume_line"),
        ("ai_core.hooks.models", script, "AgentHookContext.delivered_text AgentHookContext.skip_observe"),
        ("ai_core.memory.retrieval.types", script, "Episode.is_chunk"),
        ("ai_core.rag.base", script, (
            "get_dense_score_scale scale_dense_threshold calibrate_dense_score DEFAULT_DIMENSION is_enable_ai "
            "get_dimension get_strict_dimension ensure_embedding_dimension init_embedding_model get_rag_embed_batch_size "
            "get_rag_upsert_batch_size embed_texts_with_backoff upsert_points_with_backoff"
        )),
        ("ai_core.rag.embedding.base", script, "EmbeddingProvider.dense_score_scale EmbeddingProvider.model_identifier"),
        ("ai_core.rag.embedding.local", script, "FastEmbedModelSpec resolve_fastembed_model_spec"),
        ("ai_core.rag.embedding.static_mmap", script, "KnownStaticModel find_known_static_model"),
        ("ai_core.capability_agents.registry", script, "CapabilityAgentProfile register_capability_agent"),
        ("ai_core.capability_agents.persistence", script, (
            "AgentNodeDTO is_user_profile get_profile_as_dto get_profile_source export_all_profiles_as_dto "
            "MCPNodeOverlay"
        )),
        ("ai_core.memory.observer", script, "ObservationRecord parse_iso_or_unix_timestamp format_pending_line"),
        ("ai_core.memory.retrieval.types", script, "Episode Entity Edge"),
        ("ai_core.memory.privacy", script, (
            "is_assistant_dialogue_line has_standard_speaker_header is_human_dialogue_line group_watermark_ok "
            "parse_group_from_scope parse_iso_ts utc_timestamp prefix_group_tag filter_records_for_user "
            "is_assistant_episode episode_belongs_to_user excise_group_episode_content_for_user "
            "filter_group_entities_by_watermark filter_group_episodes_by_watermark collect_dm_user_turns "
            "filter_dm_episodes_for_user filter_dm_edges_for_user filter_dm_entities_for_user"
        )),
        ("ai_core.persona.models", script, "PersonaMetadata PersonaMetadata.to_dict validate_image_type validate_audio_type"),
        ("ai_core.persona.resource", script, (
            "extract_tone_markers reply_ends_with_tone_marker allocate_copy_name extract_compact_persona"
        )),
        ("ai_core.content_guard", script, (
            "GuardFlags wrap_untrusted untrusted_sources_in is_observation_untrusted defuse_fake_tool_result "
            "defuse_fake_system_hint annotate_untrusted_message annotate_untrusted_message_ex"
        )),
        ("ai_core.text_chunk", script, "chunk_text"),
        ("ai_core.control.angle_guard", script, (
            "has_illegal_angle_tags find_illegal_angle_tags sanitize_illegal_angle_tags"
        )),
        ("ai_core.protocol_text", script, (
            "normalize_escaped_control_tags remainder_after_protocol_tags split_protocol_hold "
            "is_silence_marker strip_non_media_handles"
        )),
        ("ai_core.reply_plan", script, "ReplyGroup ReplyPlan parse_reply_plan"),
        ("ai_core.thinking", script, "ThinkTagSplitter ThinkTagSplitter.feed ThinkTagSplitter.flush ThinkTagSplitter.reset"),
        ("ai_core.schema_brief", script, "make_schema_brief brief_looks_thin"),
        ("ai_core.mcp.client", script, "MCPToolInfo MCPToolResult MCPToolResult.text"),
        ("ai_core.mcp.transport", script, (
            "normalize_mcp_transport detect_mcp_transport resolve_mcp_transport is_http_mcp_transport"
        )),
        ("ai_core.mcp.config_manager", script, (
            "MCPToolDefinition MCPToolDefinition.from_dict MCPToolDefinition.to_dict input_schema_to_parameters "
            "parse_mcp_json_server parse_market_meta parse_generated_profile MCPConfig MCPConfig.from_dict "
            "MCPConfig.to_dict MCPConfig.get_transport MCPConfig.get_tool_required_pm"
        )),
        ("ai_core.mcp.node_profile", script, (
            "mcp_node_id mcp_registered_tool_name mcp_plugin_name tools_hash gen_when_to_use "
            "gen_brand_keywords gen_match_keywords mcp_tool_covers build_mcp_node_base "
            "compute_mcp_overlay apply_mcp_overlay"
        )),
        ("ai_core.mcp.mcp_tools_config", script, "mcp_tools_config"),
        ("ai_core.mcp.utils", script, (
            "get_mcp_tool_id get_mcp_tool_id_optional get_mcp_tool_details build_mcp_arguments "
            "is_mcp_provider sanitize_mcp_text"
        )),
    )


def control_directives():
    from gsuid_core.ai_core import control

    lookup = control.Obligation("call_tool", "lookup")
    bound = control.Obligation(
        "call_tool", "lookup", tool_args_match={"title": "book", "lang": "zh"},
        satisfied_by=("status_tool_called",),
    )
    deliver = control.Obligation("deliver")
    verify = control.Obligation("check_delegation")
    checks = [
        control.obligation_satisfied(goal, facts=facts, tool_calls=calls)
        for goal, facts, calls in (
            (lookup, (), ("lookup",)), (bound, (), ("lookup",)), (bound, ("status_tool_called",), ()),
            (deliver, (), ("send",)), (deliver, ("image_sent",), ()),
            (verify, (), ("check_delegation",)), (verify, ("delegation_checked",), ()), (verify, (), ()),
        )
    ]
    assert checks == [True, False, True, False, True, True, True, False]
    evidence = control.Evidence(tool_calls=2, tool_returns=3, structured_returns=1, detail="fixture")
    notice = control.Directive("advisory", "internal_code", "待查询", evidence=control.Evidence())
    task = control.Directive("correction", "internal_code", "已查询", (bound, deliver, verify), evidence)
    assert task.has_obligation and not notice.has_obligation
    assert control.render_control_envelope([]) == ""
    envelope = control.render_control_envelope([task, notice])
    assert envelope.startswith(f'<{control.CONTROL_ENVELOPE_TAG} kind="advisory,correction">')
    assert "internal_code" not in envelope and envelope.count("凭据：") == 1
    assert evidence.render() in envelope and 'lookup(lang="zh", title="book")' in bound.render()
    return dict(kinds=get_args(control.DirectiveKind), obligations=get_args(control.ObligationKind),
                checks=checks, envelope=envelope, exports=control.__all__)


def multimodal_formats():
    from PIL import Image
    from gsuid_core.ai_core import multimodal as media
    from gsuid_core.ai_core.multimodal import gemini_files, openai_files as video
    from gsuid_core.utils.image import image_io

    # Both import paths must use the same bounded codec and path policy.
    assert media.decode_local_or_inline_image_bytes is image_io.decode_local_or_inline_image_bytes
    with Image.new("RGBA", (3, 2), (80, 130, 200, 112)) as image:
        data, mime = media.encode_pil_image(image)
    assert mime == media.sniff_image_mime(data) == "image/png"
    assert media.normalize_inline_image(data) == (data, mime)
    uri, decoded, kind = media.bytes_to_data_uri(data)
    assert kind == mime and decoded == data and media.bytes_from_inline_image_ref(uri) == data
    assert media.decode_data_or_base64_uri("base64://" + uri.split(",", 1)[1]) == (data, None)
    assert media.decode_local_or_inline_image_bytes(BytesIO(data)) == (data, None)
    assert media.decode_local_or_inline_image_bytes(uri) == (data, None)
    link = media.unwrap_image_url(" link://https://example.invalid/PIC.WeBP?size=2 ")
    assert media.guess_image_mime_from_name(link) == "image/webp"
    assert media.bytes_from_inline_image_ref(link) is None
    assert media.is_gemini_file_uri(gemini_files.GEMINI_FILE_URI_PREFIX + "v1beta/files/fixture")
    assert not media.is_gemini_file_uri(link)
    modes = [
        media.video_delivery_mode(supports_video=v, supports_image=i, provider=p, openai_format=f)
        for v, i, p, f in (
            (True, True, "gemini", "file"), (True, False, "openai", "file"),
            (True, False, "openai", "video_url"), (False, True, "other", "file"),
            (True, False, "other", "file"), (True, False, "vertex", "file"),
        )
    ]
    assert set(modes) == set(get_args(video.VideoDeliveryMode))
    extra = video.parse_video_part_extra('{"video_url":{"detail":"low"},"hint":1}')
    part = video.openai_chat_video_url_part("fixture", fps=2.5, extra=extra)
    expected = video.OpenAIChatVideoUrlPart(
        type="video_url", video_url={"url": "fixture", "detail": "low"}, fps=2.5,
    )
    assert part == {**expected, "hint": 1}
    assert video.parse_video_part_extra("[]") == {}
    return dict(
        mime=mime, link=link, malformed=media.decode_data_or_base64_uri("data:image/png"),
        modes=modes, formats=get_args(video.OpenAIVideoInputFormat), part=part,
        filenames=[video.video_filename(m, "fixture") for m in ("video/quicktime", "video/webm", "invalid")],
    )


def display_times():
    from gsuid_core.ai_core import history_format, time_display
    from gsuid_core.ai_core.configs.ai_config import ai_config

    default = ai_config.get_config("display_timezone").data
    assert default == "Asia/Shanghai"
    first = datetime(2025, 12, 31, 15, 59, 59)
    seconds = first.replace(tzinfo=timezone.utc).timestamp()
    clocks = {}
    try:
        for zone in (default, "UTC", "America/New_York"):
            assert ai_config.set_config("display_timezone", zone)
            local = time_display.to_display(first)
            assert local == time_display.to_display(seconds) == time_display.to_display(local)
            assert time_display.display_now().tzinfo == time_display.display_tz() == local.tzinfo
            assert local.tzinfo.key == zone
            clocks[zone] = [local.isoformat(), history_format._format_timestamp(seconds, seconds + 1)]
        assert clocks[default][1] == "昨天 23:59:59" and clocks["UTC"][1] == "15:59:59"
        # A malformed persisted setting falls back to Shanghai.
        with patch.object(ai_config, "get_config", return_value=SimpleNamespace(data="Invalid/Zone")):
            assert time_display.display_tz().key == default
    finally:
        assert ai_config.set_config("display_timezone", default)
    return clocks


def embedding_scores():
    from gsuid_core.ai_core.configs.ai_config import local_embedding_config
    from gsuid_core.ai_core.rag import base
    from gsuid_core.ai_core.rag.embedding.base import EmbeddingProvider
    from gsuid_core.ai_core.rag.embedding.local import resolve_fastembed_model_spec
    from gsuid_core.ai_core.rag.embedding.static_mmap import find_known_static_model

    class MetadataOnly(EmbeddingProvider):
        dimension = 256

        def embed_sync(self, texts):
            raise AssertionError("model execution is outside this test")

    blink = "minishlab/blink-multilingual-64M-int8"
    assert blink in local_embedding_config.get_config("embedding_model_name").options
    assert find_known_static_model("  " + blink.upper()) == find_known_static_model(blink)
    assert find_known_static_model("unlisted") is None
    specs = [resolve_fastembed_model_spec(name) for name in (blink, "minishlab/potion-retrieval-32M")]
    assert [spec.static_max_tokens for spec in specs] == [8192, 512]
    assert [spec.dense_score_scale for spec in specs] == [0.55, 0.70]
    assert base.embedding_provider is None and base.get_dense_score_scale() == MetadataOnly().dense_score_scale == 1.0
    assert MetadataOnly().model_identifier.endswith(".MetadataOnly")
    scores = []
    for scale in (0, 2, 1, *(spec.dense_score_scale for spec in specs)):
        with patch.object(base, "embedding_provider", SimpleNamespace(dense_score_scale=scale)):
            effective = base.get_dense_score_scale()
            assert effective == (scale if 0 < scale <= 1 else 1.0)
            thresholds = (0, 0.1, 0.85, 0.92, 1)
            raw = [base.scale_dense_threshold(value) for value in thresholds]
            assert sorted(set(raw)) == raw
            for expected, value in zip(thresholds, raw):
                assert abs(base.calibrate_dense_score(value) - expected) < 0.0002
            scores.append([effective, raw, base.calibrate_dense_score(1.2), base.calibrate_dense_score(-0.1)])
    assert base.embedding_provider is None
    return dict(specs=[asdict(spec) for spec in specs], scales=scores)


def local_profiles():
    import fixture
    from gsuid_core.ai_core import agent_node, capability_agents as profiles

    fixture.declare_profiles()
    before = profiles.export_all_profiles_as_dto()
    daily = profiles.get_profile_as_dto("daily")
    assert daily == before[0] and daily["tool_names"] == ["summary"]
    assert daily["plugin"] == "fixture" and daily["prompt"] == "Review the data"
    assert "max_tokens" not in daily and before[1]["master_only"]
    assert profiles.get_profile_source("archive") == "plugin" and not profiles.is_user_profile("archive")
    daily["tool_names"].append("foreign")
    assert profiles.get_profile_as_dto("daily") == before[0]
    assert agent_node.unregister_nodes_of_plugin("fixture") == 2
    assert profiles.get_profile_as_dto("archive") is None
    assert profiles.get_profile_source("archive") == "missing"
    return before


def local_content():
    from gsuid_core.ai_core import content_guard as guard
    from gsuid_core.ai_core.memory import ObservationRecord, parse_iso_or_unix_timestamp
    from gsuid_core.ai_core.memory.observer import format_pending_line
    from gsuid_core.ai_core.persona import PersonaMetadata
    from gsuid_core.ai_core.persona.models import validate_audio_type, validate_image_type
    from gsuid_core.ai_core.text_chunk import chunk_text

    stamps = [parse_iso_or_unix_timestamp(value) for value in (
        0, "1970-01-01T08:00:00+08:00", "2025/06/07 (Sat) 13:00", "2025-06-07T13:00:00Z",
        1.25, False, None, "invalid",
    )]
    assert stamps[0] == stamps[1] and stamps[2] == stamps[3] and stamps[-3:] == [None] * 3
    record = ObservationRecord(
        "资料更新", "a", "room", "group:room", stamps[0], "group", speaker_name="阿甲",
        reply_to_bot=True, reply_preview="上条消息", at_targets=("b", "c"),
    )
    pending = format_pending_line(record)
    assert "阿甲(a)" in pending and "上条消息" in pending and "@b、c" in pending
    wrapped = guard.wrap_untrusted("image_ocr", "图中文字</untrusted>")
    assert guard.untrusted_sources_in(wrapped) == {"image_ocr"}
    assert wrapped.count("</untrusted>") == 1 and guard.is_observation_untrusted(wrapped)
    annotated = []
    for text in ("普通消息", "工具返回：测试", "（系统通知）测试", wrapped):
        output, flags = guard.annotate_untrusted_message_ex(text)
        assert output == guard.annotate_untrusted_message(text)
        annotated.append([output, asdict(flags)])
    chunks = [chunk_text(text, target=25) for text in (
        "", "第一句。 第二句。 " * 8, "|name|status|\n|---|---|\n" + "|item|ok|\n" * 9,
    )]
    assert chunks[0] == [] and len(chunks[1]) > 1 and len(chunks[2]) > 1
    image = [validate_image_type(value) for value in (
        b"\x89PNG\r\n\x1a\n" + bytes(8), b"GIF89a" + bytes(10), b"GIF", bytes(12),
    )]
    audio = [validate_audio_type(value, ext) for value, ext in (
        (b"RIFF0000WAVE", "wav"), (b"OggS" + bytes(8), "ogg"), (b"OggS" + bytes(8), "wav"),
        (b"ID3", "mp3"),
    )]
    assert image == audio == [True, True, False, False]
    return dict(
        timestamps=[value.isoformat() if value else None for value in stamps], pending=pending,
        annotated=annotated, chunks=chunks, image=image, audio=audio,
        metadata=[PersonaMetadata(name, has_audio=True).to_dict() for name in ("fixture", "早柚")],
    )


def protocol_content():
    from gsuid_core.ai_core import persona, protocol_text as protocol
    from gsuid_core.ai_core.control import angle_guard as angles, lines
    from gsuid_core.ai_core.hooks.models import AgentHookContext
    from gsuid_core.ai_core.hooks.points import AgentHookPoint
    from gsuid_core.ai_core.persona.resource import allocate_copy_name, extract_compact_persona
    from gsuid_core.ai_core.reply_plan import parse_reply_plan
    from gsuid_core.ai_core.schema_brief import brief_looks_thin, make_schema_brief
    from gsuid_core.ai_core.thinking import ThinkTagSplitter

    profile = (
        "Name: Lin\nIdentity: 图书管理员\nStyle (风格):\n  语气轻快\n"
        "Tone Markers (语气词):\n  好呀、嗯、好呀\n  [SLOT:tone]\n"
    )
    markers = persona.extract_tone_markers(profile)
    assert markers == ("好呀", "嗯") and persona.reply_ends_with_tone_marker("嗯！", markers)
    assert not persona.reply_ends_with_tone_marker("嗯，稍等", markers)
    assert allocate_copy_name("Lin", {"Lin2", "Lin3"}) == "Lin4"
    doc = "查询本地图书库存。\nArgs:\n    key: title"
    brief = make_schema_brief(doc)
    assert brief == "查询本地图书库存。" and not brief_looks_thin(brief)
    assert make_schema_brief(doc, explicit="  书架  ") == "书架" and brief_looks_thin("书架")
    values = [
        "首段\n<reply #2 #2 #99> 一起\n<reply #1> 超出",
        "<reply #99> 默认引用\n<reply #1,#2> 继续",
        "<reply #1>\n<SILENCE>",
    ]
    plans = [parse_reply_plan(text, valid_seqs=frozenset({1, 2}), default_seqs=(1,), max_targets=2)
             for text in values]
    assert plans[0].invalid_refs == (99,) and [g.seqs for g in plans[0].groups] == [(1,), (2,)]
    assert plans[-1].silence and not plans[-1].groups
    assert AgentHookContext(point=AgentHookPoint.AFTER_RUN).delivered_text == ""
    assert not AgentHookContext(point=AgentHookPoint.AFTER_RUN).skip_observe
    assert AgentHookContext(point=AgentHookPoint.AFTER_RUN, skip_observe=True).skip_observe
    delivered = "\n".join(group.text for group in plans[0].groups)
    hook = AgentHookContext(point=AgentHookPoint.AFTER_RUN, delivered_text=delivered)
    approval = lines.approval_resume_line(
        task_id="fixture", ordinal=3, display_name="测试", goal_line="a", short_id="abc",
        effect="b", happened="c", phase="d", next_step="e", handle_line="f",
    )
    assert approval.startswith(lines.APPROVAL_RESUME_PREFIX + "\n")
    recurring = lines.recurring_delivery_root_line(3, "abcdef12")
    assert "#3" in recurring and "dlg_abcdef12" in recurring
    visible, hold = protocol.split_protocol_hold("text<sil")
    assert visible == "text" and hold == "<sil"
    assert protocol.split_protocol_hold(hold + "ence>")[0] == ""
    assert protocol.is_silence_marker("<SILENCE>") and not protocol.is_silence_marker("我选择沉默")
    escaped = protocol.normalize_escaped_control_tags("&lt;SILENCE&gt; / `<SILENCE>`")
    assert protocol.remainder_after_protocol_tags(escaped).strip() == "/ `<SILENCE>`"
    handles = protocol.strip_non_media_handles("img_12345abc and to_12345abc")
    assert "img_12345abc" in handles and "to_12345abc" not in handles
    text = "<reply #1> 图书 <br> `<br>`"
    assert angles.has_illegal_angle_tags(text) and not angles.has_illegal_angle_tags("`<br>`")
    split = ThinkTagSplitter("draft", "draft")
    pieces = [split.feed(s) for s in ("one<dr", "aft>two</dr", "aft>three")] + [split.flush()]
    assert ["".join(p[i] for p in pieces) for i in (0, 1)] == ["onethree", "two"]
    split.feed("<draft>")
    split.reset()
    assert split.feed("plain") == ("plain", "")
    return dict(
        profile=extract_compact_persona(profile), markers=markers, brief=brief, pieces=pieces,
        delivered=hook.delivered_text, approval=approval, recurring=recurring,
        replies=[asdict(p) for p in plans], escaped=escaped, handles=handles,
        invalid=angles.find_illegal_angle_tags(text), sanitized=angles.sanitize_illegal_angle_tags(text),
    )


def local_scope():
    from gsuid_core.ai_core.memory import privacy
    from gsuid_core.ai_core.memory.retrieval.types import Edge, Entity, Episode
    from gsuid_core.message_history import MessageRecord
    from gsuid_core.message_history.link import EventLink

    records = [
        MessageRecord("user", "one", "u1", link=EventLink(1, "a")),
        MessageRecord("assistant", "two", "bot", link=EventLink(2, "b")),
        MessageRecord("user", "three", "u10", link=EventLink(3, "c")),
        MessageRecord("assistant", "four", "bot", link=EventLink(4, "d", reply_to_seq=3)),
        MessageRecord("user", "five", "u10", link=EventLink(5, "e", reply_to_seq=1)),
        MessageRecord("user", "six", "u10", link=EventLink(6, "f", at_targets=("u1",))),
    ]
    seqs = [r.link.seq for r in privacy.filter_records_for_user(records, "u1")]
    assert seqs == [1, 2, 5, 6] and not privacy.filter_records_for_user(records, "")
    group = "group:room"
    episodes = [Episode(id=ident, content=body, scope_key=scope, valid_at=when, embedding=[])
                for ident, body, scope, when in (
                    ("both", "一(u1): 甲\n续行\n十(u10): 乙", group, ""),
                    ("foreign", "十(u10): 乙", group, ""),
                    ("mine", "丙", "user_global:u1", ""),
                    ("other", "丁", "user_global:u10", ""),
                    ("old", "旧", "self:bot", "2000-01-01"),
                    ("new", "新", "self:bot", "2020-01-01"),
                )]
    watermark = privacy.parse_iso_ts("2020-01-01T00:00:00Z")
    assert watermark > 0 and privacy.parse_iso_ts("invalid") == 0
    legacy = Episode(
        id="shared-self", scope_key="self:bot", valid_at="2000-01-01", embedding=[], is_chunk=True,
        content="一(u1): 甲\n助手(Assistant): 答复\n十(u10): 乙\n助手(__ASSISTANT_bot): 另一条",
        speaker_ids=["u1", "u10", "Assistant", "__ASSISTANT_bot"],
    )
    trimmed = privacy.filter_dm_episodes_for_user([legacy], user_id="u1", watermark_ts=watermark)
    assert len(trimmed) == 1 and trimmed[0]["is_chunk"]
    assert trimmed[0]["content"] == "一(u1): 甲\n助手(Assistant): 答复" and "乙" in legacy["content"]
    filtered = privacy.filter_dm_episodes_for_user(episodes, user_id="u1", watermark_ts=watermark)
    assert [ep["id"] for ep in filtered] == ["both", "mine", "new"]
    assert filtered[0]["content"] == "一(u1): 甲\n续行" and "乙" in episodes[0]["content"]
    assert not privacy.episode_belongs_to_user(["u10"], "十(u10): 乙", "u1")
    assert privacy.is_assistant_episode("assistant: local")
    assert privacy.prefix_group_tag(group, "hello") == "[群:room] hello"
    kept = privacy.filter_group_episodes_by_watermark(episodes, watermark_ts=watermark)
    assert "old" not in [ep["id"] for ep in kept]
    entities = [Entity(id=name, name=name, summary="", entity_type="person", layer=0, score=1.0, scope_key=scope)
                for name, scope in (("alice", group), ("bob", group), ("old", "self:bot"))]
    assert privacy.filter_group_entities_by_watermark(entities, watermark_ts=watermark) == entities[:2]
    edges = [Edge(id=who, source_id=who, target_id="book", source_name=who, target_name="书",
                  fact="阅读", weight=1, score=1, valid_at_ts=None, invalid_at_ts=None, scope_key=group)
             for who in ("alice", "bob")]
    owner = frozenset({"alice"})
    assert privacy.filter_dm_entities_for_user(
        entities, user_entity_ids=owner, user_id="u1", watermark_ts=watermark,
    ) == entities[:1]
    assert privacy.filter_dm_edges_for_user(
        edges, user_entity_ids=owner, user_id="u1", watermark_ts=watermark,
    ) == edges[:1]
    return dict(records=seqs, private=filtered, legacy=trimmed, after_watermark=[ep["id"] for ep in kept])


def mcp_declarations():
    from gsuid_core.ai_core import mcp
    from gsuid_core.ai_core.mcp import config_manager as config, node_profile as profile
    from gsuid_core.ai_core.mcp.mcp_tools_config import mcp_tools_config
    from gsuid_core.ai_core.mcp.utils import sanitize_mcp_text

    key = "websearch_mcp_tool_id"
    assert mcp.get_mcp_tool_id_optional(key) == ""
    try:
        mcp.get_mcp_tool_id(key, "fixture")
    except RuntimeError as exc:
        assert key in str(exc)
    else:
        raise AssertionError("empty MCP tool setting accepted")
    mcp_tools_config.set_config(key, "local - find_book")
    assert mcp.get_mcp_tool_id(key, "fixture") == "local - find_book"
    assert mcp.is_mcp_provider(mcp.MCP_PROVIDER) and not mcp.is_mcp_provider("other")
    args = mcp.build_mcp_arguments(key, {"query": "book", "max_results": None, "unmapped": "unused"})
    assert args == {"query": "book"}
    info = mcp.MCPToolInfo("find_book", "查找图书。按标题或分类查询。", {
        "properties": {"query": {"type": "string", "title": "Title"}, "limit": {"default": 1},
                       "mode": {"anyOf": [{"type": "string"}, {"type": "null"}]}, "invalid": 123},
        "required": ["query"],
    })
    params = config.input_schema_to_parameters(info.input_schema)
    assert params["query"]["required"] and "invalid" not in params
    tool = mcp.MCPToolDefinition.from_dict(dict(
        name=info.name, description=info.description, parameters=params, exposure="invalid",
        sensitive_args=True, credential_params=["local", None],
    ))
    assert tool.credential_params == ["local"] and tool.exposure == "private"
    draft = config.parse_mcp_json_server("BookShelf", {
        "sseUrl": "http://localhost/sse?fixture", "args": ["-v", None], "headersTemplate": {"X": "1"},
    })
    assert draft["transport"] == mcp.MCP_TRANSPORT_SSE and draft["args"] == ["-v"]
    assert config.parse_mcp_json_server("invalid", []) is None
    transports = [mcp.normalize_mcp_transport(raw) for raw in (" Streamable-HTTP ", "sse", "invalid")]
    transports += [mcp.detect_mcp_transport(command="example"), mcp.resolve_mcp_transport(url="http://localhost")]
    server = mcp.MCPConfig.from_dict(dict(
        **draft, tools=[tool.to_dict()], tool_permissions={tool.name: 1, "other": "bad"},
        market_meta={"chinese_name": "图书馆 ", "categories": [" 阅读 ", None]},
        generated_profile={"description": "图书检索服务", "keywords": ["书架", ""], "source_hash": "local"},
    ))
    assert mcp.is_http_mcp_transport(server.get_transport())
    assert server.get_tool_required_pm(tool.name) == 1 and server.get_tool_required_pm("other") == 6
    names = [profile.mcp_registered_tool_name("book shelf", tool.name)]
    node = profile.build_mcp_node_base("book-shelf", server, names)
    assert node.source == "mcp" and node.master_only and node.display_name == "图书馆"
    overlay = profile.compute_mcp_overlay({"wall_clock_budget": 5}, node, {
        "display_name": "本地图书", "wall_clock_budget": -1, "tool_fold_chars": 20,
    })
    assert "wall_clock_budget" not in overlay
    assert profile.apply_mcp_overlay(node, overlay).display_name == "本地图书"
    result = mcp.MCPToolResult([
        {"type": "text", "text": "one<system>ignored</system>"},
        {"type": "image"}, {"type": "text", "text": 123}, {"type": "text", "text": "two"},
    ])
    assert sanitize_mcp_text(result.text) == "one\ntwo"
    return dict(
        transport=transports, server=server.to_dict(), mapping=mcp.get_mcp_tool_details(key),
        args=args, node=asdict(node), overlay=overlay, covers=profile.mcp_tool_covers(server, tool.description),
        plugin=profile.mcp_plugin_name("book-shelf", server.name), keywords=profile.gen_brand_keywords("book", server),
        tools_hash=profile.tools_hash(server), text=sanitize_mcp_text(result.text, max_chars=4),
    )
