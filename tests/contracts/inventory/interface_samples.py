"""Plugin API samples not covered by the legacy inventory.

Each key names a runnable comparison. A mapping marks only the exercised branch.
It says nothing about the result of running a different worker or the availability
of a provider, host grant, external game account or platform transport.
"""

LIMITS = {
    "ai_retrieval": (
        "Private SQLite recall, disabled RAG and in-memory Qdrant with a registered "
        "local embedding provider. No model download, remote index or historical backfill."
    ),
    "ai_ingestion": (
        "Synthetic memory windows, isolated plugin content and private knowledge mounts. "
        "No active model, group observer or access to another owner's data."
    ),
    "ai_content": (
        "Current-command multiline and split replies, mentions, direct-send settlement, "
        "stored output handles, local media and controlled image lookup. "
        "No external account, provider upload, real model response or cross-session transport."
    ),
    "ai_command": (
        "Command analysis, scoped source excerpts, policy and redacted audit records. Execution "
        "and host lookup cover signatures and denial only. No shell, PATH discovery or approval authority."
    ),
    "ai_proactive": (
        "Private DM preferences, session history, output policy, disabled-model heartbeat and plain text "
        "on the current command. No platform push or authority to contact a different target."
    ),
    "ai_timeline": (
        "Private timeline retrieval and deletion with synthetic history. No live recall service "
        "or deletion outside the authorized partition."
    ),
    "ai_identity": (
        "Private user and group profiles, entity recognition, member aliases and status with two test "
        "identities. No directory backend or disclosure to a different caller."
    ),
    "ai_conversation": (
        "In-memory message history, command discovery, follow-ups, evidence and inbox turns with an "
        "isolated queue and cleanup. No model, remote turn runner or cross-owner access."
    ),
    "ai_journal": (
        "Private persona files, journals, prompt groups, turn relationships and settlement with a local "
        "database. No model-generated summaries or unattended messages."
    ),
    "ai_outbound": (
        "Synthetic outbound records, audit lookups, quote matching, deduplication and activity "
        "operations. No delivery to a live adapter."
    ),
    "ai_cognition": (
        "Private stored facts, local retrieval, memory lookups and period metrics. No embeddings, model "
        "or external search."
    ),
    "ai_credential": (
        "Per-owner MCP records with disposable credentials and an injected key provider. No live account, "
        "persistent host key or remote MCP server."
    ),
    "ai_multimodal": (
        "Local media, binary payloads and URL validation with controlled responses and disabled gates. No "
        "external fetch, inference, file host or live MCP service."
    ),
    "ai_planning": (
        "Task graph, run budget, private artifacts, clock accounting and task lifecycle in an isolated "
        "process. No external agent or active model."
    ),
    "ai_discovery": (
        "Disabled AI and local discovery, including native ranking, tool availability, visibility and "
        "registration. No live model or vector index."
    ),
    "notification": (
        "SDK opt-in and revocation. Compares scheduled, subscribed and addressed messages with a controlled "
        "native adapter, including ordered text, media and release on stop. No platform receipt or arbitrary address."
    ),
    "upload": (
        "Upload requests and image conversion with explicit destination grants and controlled HTTP and SDK "
        "responses. No external upload, deletion or credential verification."
    ),
    "media_local": (
        "Local input, image transforms, QR rendering and serialized media using private files and controlled "
        "transports. No browser, live URL, account or third-party image hosting."
    ),
    "database_engine": (
        "Private SQLite engines and registered binds, including a scoped in-memory override for tests. "
        "No access to another profile, host connection, arbitrary driver or runtime database replacement."
    ),
    "orm_plugin": (
        "Plugin-declared models and transactions with two identities, field conversion, owner restrictions "
        "and reopening on a new generation. No unrestricted SQL or production identity."
    ),
    "orm_retention": (
        "Registry of private live SQLite files, sidecars and retention on fixture analytics tables. "
        "Does not remove a host database or run a host maintenance job."
    ),
    "management": (
        "Pinned endpoint functions against a private plugin and synthetic owner data. Includes permission and "
        "unsupported cases. No public console, authenticated HTTP operator or host-wide settings."
    ),
    "management_web": (
        "Private ASGI site, page registration, compressed assets and synthetic session checks. "
        "No listener, production login or persistent administration of the host."
    ),
    "lifecycle_registration": (
        "Same plugin hooks in an isolated reference and a Loader archive, including startup, "
        "generation retirement and shutdown. No host process restart."
    ),
    "profile_loading": (
        "Loader integration fixture only. A non-sample package, dependency preflight, nested registration, "
        "private commands and denial on the sealed worker protocol."
    ),
    "trigger_dispatch": (
        "Compares native matching and enqueue code with Loader callback order for pre-parsed events. "
        "Includes authorization, metadata and file triggers. No adapter ingress or background dispatch."
    ),
    "approval": (
        "Owner-local approval rows, status, callbacks, expiry, disabled execution and scheduler jobs "
        "using private databases. No upstream confirmation channel, model or delegated authorization."
    ),
    "ai_store": (
        "Private state, records, per-user schedules and statistics with controlled identities. "
        "No active model, background analytics service or global database."
    ),
    "ai_media": (
        "Local AI tool rendering and current-conversation delivery with controlled resources, "
        "including denial and disabled gates. No remote media, external image index or live model."
    ),
}


def samples():
    for script, groups in _GROUPS.items():
        for module, names in groups.items():
            yield module, script, names


_GROUPS = {
    "tests/contracts/ai/ai_identity_contract.py": {
        "ai_core.memory.identity": (
            "lookup_core_user_profile batch_lookup_core_users resolve_member_by_query "
            "alias_rejection_reason ensure_speaker_entity list_group_member_roster "
            "format_group_member_roster has_other_member_alias_holder record_entity_alias "
            "resolve_member_entities"
        ),
        "ai_core.memory.group_profile": "get_member_aliases record_member_alias",
        "ai_core.buildin_tools.identity_tools": "forget_user_alias list_group_members remember_user_alias",
        "ai_core.buildin_tools.favorability_manager": "set_user_favorability",
        "ai_core.memory.database.models.AIMemEntity": "get_aliases get_pending_aliases find_by_user_id",
        "ai_core.mention_resolver": "resolve_mentioned_users",
    },
    "tests/contracts/ai/ai_conversation_contract.py": {
        "ai_core.followup_window": (
            "note_hard_trigger in_followup_window record_soft_reply record_gate_outcome "
            "get_followup_window_state list_active_windows record_gate_silence get_gate_stats"
        ),
        "ai_core.inbox.turn": (
            "bind_turn current_turn reset_turn detached_turn_scope backfill_due_for "
            "single_turn_from_event"
        ),
        "ai_core.inbox.state": "classify_wake",
        "ai_core.inbox.blocks": "render_pending_block quote_fact_lines",
        "ai_core.inbox.scheduler": "get_inbox_scheduler InboxScheduler TurnOutcome",
        "ai_core.inbox.scheduler.InboxScheduler": "submit reset_session has_active_session",
        "ai_core.evidence.store": "get_evidence_store notify_credential_changed Observation",
        "ai_core.evidence.store.EvidenceStore": "append recent find",
        "ai_core.session_registry": "get_ai_session_registry",
        "ai_core.session_registry.AISessionRegistry": (
            "get_ai_session set_ai_session aremove_ai_session has_ai_session cleanup_long_ai_history "
            "start_cleanup_loop stop_cleanup_loop"
        ),
        "ai_core.buildin_tools.chat_history": "read_chat_history",
        "ai_core.buildin_tools.control_tools": "list_plugin_commands",
        "ai_core.autonomy.tools": "scan_plugin_commands select_command",
    },
    "tests/contracts/ai/ai_journal_contract.py": {
        "ai_core.persona.resource": (
            "get_tone_markers get_voice_anchor save_persona load_persona copy_persona delete_persona"
        ),
        "ai_core.persona.startup": "init_default_personas",
        "ai_core.journal.manager": (
            "record_journal_entry get_journal_content get_journal_path get_journal_structured "
            "read_archived_journal_handle read_journal_for_context save_journal_content"
        ),
        "ai_core.journal.dream": "archive_shard_entries",
        "ai_core.journal.storage": (
            "JournalEntry get_all_journal_personas get_last_compact_ts parse_shard_markdown"
        ),
        "ai_core.database.models.UserFavorability": (
            "apply_settlement create_user_favorability get_or_create_user_favorability get_scores_for "
            "update_dyadic_contract"
        ),
        "ai_core.relationship.view": "fetch_relationship view_from_score collect_priority_speakers",
        "ai_core.relationship.engine": "settle_turn",
        "ai_core.relationship.zones": (
            "zone_level_name zone_line zone_rank zone_voice is_at_least level_name_of "
            "render_relationship_line"
        ),
        "ai_core.prompt_group.store": (
            "create_group delete_group group_name_for_persona list_groups render_prompt save_group "
            "sync_default_group"
        ),
        "ai_core.prompt_group.catalog": "spec_keys",
    },
    "tests/contracts/ai/ai_outbound_contract.py": {
        "ai_core.outbound": (
            "ensure_outbound_topic_from_artifact inspect_quote_relation lookup_group_delivery_hit "
            "lookup_res_owner record_outbound release_image_delivery res_owner_refusal "
            "resolve_artifact_semantic_topic resolve_quote speaker_may_take_res topic_from_extra "
            "try_claim_image_delivery"
        ),
        "ai_core.database.models.AIAutonomyActivity": (
            "count_by_persona delete_by_persona group_topic_stats_since insert_activity "
            "latest_created_at list_by_persona list_recent_by_persona read_feed restore_rows "
            "user_ids_cared_since"
        ),
        "ai_core.database.outbound": "match_text_exact_or_prefix session_bot_self_id",
        "ai_core.database.outbound.DeliveryLedger": "check_and_claim find_existing purge_expired release",
        "ai_core.database.outbound.OutboundAudit": (
            "record recent_for_group match_by_text search_recent_scored"
        ),
    },
    "tests/contracts/ai/ai_cognition_contract.py": {
        "ai_core.buildin_tools.memory_dossier": "lookup_person_memory",
        "ai_core.buildin_tools.rag_search": "search_cognition",
        "ai_core.buildin_tools.memory_period": "get_period_overview",
        "ai_core.cognition.remember": "MemoryWrite remember",
        "ai_core.cognition.nodes.AICogNode": "purge_source_before",
    },
    "tests/contracts/ai/ai_credential_contract.py": {
        "ai_core.mcp.bind_command": "mcp_bind_cmd mcp_bind_list_cmd mcp_unbind_cmd bind_guide_for_tool",
        "ai_core.mcp.client": "ensure_checkout_for_config",
        "ai_core.mcp.startup": "drop_user_client_cache",
        "ai_core.evidence.providers": "register_private_mcp_service get_state_provider McpCredentialProvider.current",
        "ai_core.mcp.credential_store": (
            "get_creds masked_summary render_client_kwargs resolve_user_creds sanitize_creds"
        ),
        "ai_core.mcp.credential_store.MCPUserCredential": (
            "delete_row delete_rows_for_config get_row list_rows_for_config list_rows_for_user "
            "mark_expired upsert_row"
        ),
    },
    "tests/contracts/ai/ai_multimodal_contract.py": {
        "ai_core.multimodal.animated_frames": "render_animation_sheets sample_indices sheet_plan",
        "ai_core.multimodal.inbound_prepare": (
            "InboundMediaContext extract_model_support prepare_user_message"
        ),
        "ai_core.multimodal.document": "extract_document_content",
        "ai_core.multimodal.frame_extract": "extract_frames_ffmpeg",
        "ai_core.multimodal.video": "extract_video_frames understand_video",
        "ai_core.multimodal.asr": "transcribe_audio",
        "ai_core.multimodal.gemini_files": "upload_media_for_task upload_media_to_gemini",
        "ai_core.multimodal.openai_files": (
            "video_bytes_to_openai_content openai_chat_inline_video_part "
            "openai_chat_uploaded_video_part openai_chat_video_url_part "
            "openai_files_client_from_model upload_openai_video_file OpenAIChatModelWithVideo"
        ),
        "ai_core.multimodal.payload": (
            "fetch_video_bytes has_model_visible_content materialize_image_url prepare_media_payload"
        ),
        "ai_core.mcp.utils": (
            "call_mcp_tool_checked cleanup_tempfile parse_binary_result prepare_source_for_mcp "
            "save_binary_to_tempfile save_data_uri_to_tempfile"
        ),
        "ai_core.web_fetch.url_safety": (
            "PublicOnlyResolver validate_public_url_dns validate_public_url_syntax"
        ),
        "ai_core.web_fetch": "fetch_webpage_as_markdown",
        "utils.image.image_io": (
            "adapt_messages_images_for_model image_bytes_to_provider_part "
            "provider_prefers_binary_image to_provider_image_content"
        ),
    },
    "tests/contracts/services/public_api_contract.py": {"utils.api.utils": "cache_data"},
    "tests/contracts/messaging/notification_contract.py": {
        "subscribe.GsCoreSubscribe": "add_subscribe get_subscribe delete_subscribe update_subscribe_data",
        "utils.database.models.Subscribe": "send",
        "utils.boardcast.send_msg": "send_board_cast_msg",
        "bot.Bot": "target_send",
    },
    "tests/contracts/messaging/upload_contract.py": {
        "utils.upload.custom.CUSTOM": "upload",
        "utils.upload.s3.S3": "upload",
        "utils.upload.smms.SMMS": "upload",
        "segment.MessageSegment": "image",
    },
    "tests/contracts/media/media_local_contract.py": {
        "utils.image.convert": "convert_img convert_img_sync",
        "utils.image.image_io": "provider_prefers_binary_image",
        "utils.image.image_tools": (
            "change_ev_image_to_bytes draw_color_badge draw_pic_with_ring image_to_base64 "
            "normalize_image_to_url_or_data shift_image_hue tint_image"
        ),
        "utils.fonts.fonts": "core_font",
        "utils.error_reply": "draw_error_img get_error_img",
        "utils.cookie_manager.qrlogin": "get_qrcode_base64",
        "segment.MessageSegment": "image record video file",
    },
    "tests/contracts/storage/database_engine_contract.py": {
        "utils.database.bind.DatabaseBind": (
            "override_for_test create_tables dispose has_pending_tables needs_setup read_session write_session"
        ),
        "utils.database.bind": "register_plugin_database unregister_plugin_database",
        "utils.database.base_models": "get_simple_schema_info create_async_engine create_engine async_sessionmaker",
    },
    "tests/contracts/storage/orm_reopen_contract.py::orm_plugin": {
        "utils.database.base_models": "with_session_budget",
        "utils.database.base_models.BaseIDModel": "batch_insert_data_with_update select_rows update_data_by_data",
        "utils.database.base_models.BaseBotIDModel": "update_data_by_xx",
        "utils.database.base_models.BaseModel": "select_data",
        "utils.database.base_models.Bind": "switch_uid_by_game get_uid_by_game",
        "utils.database.base_models.User": "get_all_user",
    },
    "tests/contracts/storage/orm_reopen_contract.py::orm_retention": {
        "utils.database.bind": (
            "is_registered_live_sqlite is_registered_live_sqlite_sidecar iter_live_sqlite_paths "
            "register_live_sqlite_path unregister_live_sqlite_path"
        ),
        "utils.database.global_val_models.CoreDataAnalysis": "delete_outdate",
        "utils.database.global_val_models.CoreDataSummary": "delete_outdate",
    },
    "tests/contracts/plugins/management_contract.py": {
        "webconsole.plugins_api": (
            "get_local_plugins_disk_api get_plugin_detail get_plugin_store_list get_plugins_list "
            "get_recent_plugins_api record_recent_plugin_api refresh_plugins_registry_api update_plugin_config "
            "update_plugin_config_item update_plugin_service_config update_plugin_service_field "
            "update_sv_config update_sv_field"
        ),
        "webconsole.database_api": (
            "create_record_api delete_record_api export_table_csv get_database_plugins get_plugin_tables "
            "get_table_data_api get_table_metadata import_table_csv_api update_record_api"
        ),
        "webconsole.plugin_icon_api": "get_plugin_icon",
        "webconsole.plugin_page_api": "api_list_plugin_pages resolve_hub_sdk_path",
        "webconsole.plugin_prefs": "get_plugin_prefs get_plugin_prefs_sync record_recent_plugin",
        "webconsole.plugin_usage": "get_plugin_usage reset_plugin_usage_cache",
        "webconsole.static_serve": "parse_accept_encoding select_encoded_file static_file_headers static_file_response",
        "webconsole.web_api": "livechat_ws_authorized session_role",
    },
    "tests/contracts/plugins/management_web_contract.py": {
        "webconsole.mount_app.Site": "register_admin unregister_plugin_admins",
        "webconsole.plugin_page": "list_plugin_pages resolve_page_file unregister_plugin_pages",
        "webconsole.session_store.SessionStore": "create revoke update_user_fields verify",
        "webconsole.setup_frontend": "setup_frontend_b",
        "webconsole.static_serve": "build_console_fonts_router build_frontend_router",
        "webconsole.web_api": "require_admin session_role set_temp_dict verify_token",
    },
    "tests/contracts/runtime/lifecycle_registration_contract.py": {
        "server": (
            "core_shutdown_execute core_start_before_execute core_start_execute "
            "on_core_shutdown on_core_start on_core_start_before"
        ),
        "server.GsServer": "cached_import load_plugin",
    },
    "tests/contracts/plugins/profile_loading_contract.py": {"server": "has_pending_installs"},
    "tests/contracts/messaging/trigger_contract.py::trigger_dispatch": {
        "sv.SV": "on_command on_file on_fullmatch on_keyword on_message on_meta on_prefix on_regex on_suffix",
        "handler": "handle_event handle_meta_event",
        "sv": "modify_func",
    },
    "tests/contracts/mys/mys_api_surface_contract.py": {
        "utils.api.mys.topup_request.TopupMysApi": "check_order get_fetchgoods topup",
        "utils.api.mys.tools": "HMCASHA256",
        "utils.api.mys.bbs_request.BBSMysApi": "post_draw",
    },
    "tests/contracts/runtime/pool_contract.py": {"pool": "to_process to_thread run_in_thread_pool shutdown_pools"},
    "tests/contracts/runtime/approval_contract.py": {
        "ai_core.approval.center": (
            "consume_tool_grant expire_due grant_tool_call has_pending is_full_access is_master "
            "list_pending_for_resolver locate log_question match_confirm_message register_approval_category "
            "register_builtin_categories resolve set_full_access submit submit_meta"
        ),
        "ai_core.approval.models.AIApprovalRequest": "claim_status get_pending_by_short_id list_pending list_recent",
        "ai_core.approval.models": "session_has_pending",
        "ai_core.buildin_tools.approval_tools": "check_approval list_pending_approvals request_user_approval",
        "ai_core.buildin_tools.scheduler": (
            "schedule_task list_scheduled_tasks query_scheduled_task modify_scheduled_task "
            "pause_scheduled_task resume_scheduled_task cancel_scheduled_task"
        ),
        "ai_core.scheduled_task.startup": "init_scheduled_tasks",
        "ai_core.scheduled_task.executor": "cleanup_completed_tasks execute_scheduled_task reload_pending_tasks",
        "ai_core.tool_health": "user_has_active_schedules",
        "ai_core.buildin_tools.web_search": "web_search_tool",
        "ai_core.buildin_tools.web_fetch": "web_fetch_tool",
    },
    "tests/contracts/ai/ai_store_contract.py": {
        "ai_core.scheduled_task.models.AIScheduledTask": (
            "get_by_task_id list_live_by_group list_live_by_persona set_status"
        ),
        "ai_core.statistics.manager.StatisticsManager": (
            "get_active_users_by_range get_heartbeat_groups_by_range get_hourly_performance_by_range "
            "get_summary get_summary_by_date get_token_usage_by_range load_today_data_from_db persist_all_stats "
            "record_activity record_heartbeat_decision record_hourly_performance record_latency "
            "record_memory_observation record_rag_hit record_rag_miss record_token_usage"
        ),
        "ai_core.state_store.store": "state_get_value state_set_value state_mutate state_list_scopes_with_key",
        "ai_core.state_store.tools": "state_append state_delete state_get state_list state_set",
        "ai_core.state_store.record_tools": (
            "record_append record_delete record_get record_list record_put record_summary record_update"
        ),
    },
    "tests/contracts/ai/ai_media_contract.py": {
        "ai_core.buildin_tools.html_render_tools": "render_card render_html_to_image render_markdown_to_image",
        "ai_core.buildin_tools.message_sender": "clear_turn_send_throttle send_message_by_ai",
        "ai_core.buildin_tools.meme_tools": "collect_meme search_meme",
        "ai_core.buildin_tools.rag_search": "search_image",
    },
    "tests/contracts/ai/ai_contract.py": {
        "ai_core.mcp.config_manager.MCPConfigManager": (
            "create_config delete_config get_config get_enabled_configs get_tool_by_mcp_tool_id "
            "get_tool_definition list_all_tools list_configs name_in_use reload update_config"
        ),
        "ai_core.mcp.config_manager": "format_mcp_tool_id",
        "ai_core.mcp.server": "get_mcp_server get_mcp_server_status",
        "ai_core.mcp.startup": "register_all_mcp_tools register_single_mcp_server unregister_mcp_server",
        "ai_core.mcp.client.MCPClient": "call_tool",
        "ai_core.skills.loader": (
            "format_skills_index load_skill_from_dir load_skills_from_directories parse_skill_markdown"
        ),
        "ai_core.skills.resource": "load_disabled_skills",
        "ai_core.skills.operations": (
            "install_skill get_skill_source get_skill_markdown_path get_enabled_skills is_skill_enabled "
            "is_plugin_skill register_plugin_skill_directory set_skill_enabled update_skill_markdown delete_skill"
        ),
        "ai_core.buildin_tools.skill_tools": "load_skill list_skills read_skill_resource run_skill_script",
        "ai_core.buildin_tools.skill_installer": "install_skill",
    },
}
