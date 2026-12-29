"""Behavior probes for the current reference, grouped by public API."""

from contracts.inventory.interface_samples import samples as interface_samples


def _adapter_and_storage_probes():
    """Link operations to the classes that define them in the current source tree."""
    identity = "tests/contracts/messaging/bot_identity_contract.py"
    adapter_log = "tests/contracts/config/adapter_log_contract.py"
    routing = "tests/contracts/messaging/sv_routing_contract.py"
    orm = "tests/contracts/storage/orm_contract.py"
    cache = "tests/contracts/storage/cache_contract.py"
    providers = "tests/contracts/services/public_api_contract.py"
    directory = "tests/contracts/storage/user_directory_contract.py::core_directory"
    language = "tests/contracts/config/user_language_contract.py"
    requests = "tests/contracts/mys/mys_request_types_contract.py"
    user_methods = "insert_user get_user_lang set_user_lang get_names_by_ids get_group_ids_for_user"
    return (
        ("gscore_sdk.wire.messages.Event", identity, "WS_BOT_ID real_bot_id __eq__ __hash__"),
        ("gscore_sdk.wire.messages.MessageReceive", identity, "bot_self_id group_id"),
        ("bot.Bot", adapter_log, "logger"),
        ("gs_logger.GsLogger", adapter_log, "__init__ error get_msg_send info success warning"),
        ("sv", routing, "get_plugin_available_prefix get_plugin_prefixs"),
        ("sv.Plugins", routing, "set"),
        ("trigger", routing, "registry_version"),
        ("utils.database.models.CoreUser", directory, user_methods),
        ("utils.database.models.CoreUser", directory, (
            "get_all_user get_all_user_list get_distinct_user_count get_group_all_user "
            "get_group_all_user_count clean_repeat_user"
        )),
        ("utils.database.models.CoreGroup", directory, "insert_group get_all_group update_group_counts"),
        ("utils.database.models.CoreUser", language, user_methods),
        ("bot", language, "call_bot"),
        ("bot.Bot", language, "get_lang t"),
        ("utils.database.base_models.Bind", "tests/contracts/accounts/binding_snapshot_contract.py", "get_uid_by_game"),
        ("utils.database.base_models.Bind", orm, "get_uid_list_by_game switch_uid_by_game"),
        ("utils.database.base_models.BaseIDModel", orm, "base_select_data get_gameid_name"),
        ("utils.database.base_models.BaseBotIDModel", orm, "update_data_by_uid update_data_by_uid_without_bot_id"),
        ("utils.database.base_models.User", orm, "get_switch_open_list select_data_by_uid delete_user_data_by_uid"),
        ("utils.database._legacy_mihoyo_models.GsUID", orm, "get_main_uid uid_exist update_data"),
        ("utils.api.mys.base_request.BaseMysApi", orm, (
            "get_uid get_ck get_stoken get_user_fp get_device_id get_user_device_id"
        )),
        ("utils.database.base_models.Cache", cache, "insert_cache_data refresh_cache select_cache_cookie"),
        ("utils.database.base_models.User", cache, "get_random_cookie"),
        ("utils.database.models", cache, "GsCache"),
        ("utils.api.mys.base_request", requests, "GsUID GsUser"),
        ("utils.api.mys.request.MysApi", requests, (
            "get_info get_spiral_abyss_info get_character_list get_character get_daily_data "
            "get_poetry_abyss_data get_season_post_data get_batch_compute_info"
        )),
        ("utils.api.akashadata.request", providers, (
            "get_akasha_abyss_info get_akasha_all_char_info get_akasha_abyss_rank"
        )),
        ("utils.api.ambr.request", providers, (
            "get_ambr_daily_data get_ambr_event_info get_ambr_char_list get_ambr_weapon_list "
            "get_ambr_reliquary_list get_ambr_char_data get_ambr_weapon_data get_ambr_reliquary_data "
            "get_ambr_monster_data get_ambr_gcg_detail get_ambr_gcg_list get_ambr_monster_list "
            "get_all_upgrade get_all_book_id get_book_volume get_story_data get_ambr_icon"
        )),
        ("utils.api.enka.request", providers, "get_enka_info"),
        ("utils.api.hhw.request", providers, "get_abyss_review get_abyss_review_raw"),
    )


def _player_read_probes():
    card = "tests/contracts/mys/mys_role_card_contract.py::mys_role_card_loader"
    errors = "tests/contracts/mys/mys_read_error_contract.py"
    records = "tests/contracts/accounts/genshin_role_records_contract.py"
    inbound = "tests/contracts/storage/user_directory_contract.py::inbound_profile"
    inventory = "tests/contracts/accounts/upstream_account_contract.py"
    request = "utils.api.mys.request.MysApi"
    base = "utils.api.mys.base_request.BaseMysApi"
    return (
        ("utils.api.mys_api", card, "__getattr__"),
        (request, card, "get_mihoyo_bbs_info get_daily_data"),
        (base, card, "simple_mys_req_by_region simple_mys_req get_ck"),
        (base, errors, "_mys_request _mys_req_get endpoint_request"),
        (request, errors, "get_mihoyo_bbs_info"),
        (base, records, "simple_mys_req endpoint_request"),
        (request, records, "get_info get_gcg_info get_gcg_deck get_poetry_abyss_data"),
        ("handler", inbound, "handle_event _flush_user_group_buffer"),
        ("utils.database.models.CoreUser", inbound, "set_user_lang get_names_by_ids"),
        ("utils.database.base_models.Bind", inventory, "get_all_uid_list_by_game"),
        ("utils.database.base_models.User", inventory, "get_all_cookie get_all_stoken"),
    )


def _transport_probes():
    group = "tests/contracts/storage/sqlite_writes_contract.py::database_group"
    notifications = "tests/contracts/messaging/notification_contract.py"
    web = "tests/contracts/plugins/management_web_contract.py"
    http = "tests/contracts/ai/ai_http_contract.py"
    trigger = "tests/contracts/ai/ai_trigger_contract.py"
    kits = "tests/contracts/ai/ai_persona_contract.py::ai_kit"
    meme = "tests/test_ai_meme.py"
    return (
        ("utils.database.models", group, "_GROUP_COUNT_UPDATE_CHUNK CoreGroup.update_group_counts"),
        ("utils.database.base_models", group, (
            "_UPSERT_CHUNK BaseIDModel.batch_insert_data BaseIDModel.batch_insert_data_with_update"
        )),
        ("subscribe.GsCoreSubscribe", notifications, "add_subscribe get_subscribe update_subscribe_data delete_subscribe"),
        ("utils.database.models.Subscribe", notifications, "send"),
        ("utils.boardcast.send_msg", notifications, "send_board_cast_msg"),
        ("bot.Bot", notifications, "send target_send"),
        ("bot._Bot", notifications, "target_send"),
        ("webconsole.backup_api", "tests/contracts/storage/backup_files_contract.py", (
            "BackupTreeHint BackupTreeNode BackupTreeListing BackupHintEntry FILE_TREE_PAGE "
            "list_backup_dir get_backup_file_tree get_backup_hint_entries"
        )),
        ("webconsole.message_api", web, "_html_to_push_messages _load_resource_image_sync get_resource_image"),
        ("segment", web, "_save_local_image_sync"),
        ("utils.plugins_config.button_action", web, "register_config_button running_task _mount"),
        ("ai_core.trigger_bridge", trigger, "_register_trigger_as_ai_tool _MCP_TRIGGER_REGISTRY"),
        ("ai_core.rag.tools", trigger, "get_main_agent_tools init_tools_collection sync_tools search_tools"),
        ("ai_core.rag.image_rag", trigger, (
            "init_image_collection add_manual_image_to_db search_images get_image_path_by_query "
            "load_image_from_path delete_image_from_db"
        )),
        ("ai_core.rag.collection_migration", trigger, (
            "save_payload_backup find_latest_payload_backup load_payload_backup remove_payload_backup"
        )),
        ("ai_core.rag.knowledge", trigger, (
            "init_knowledge_collection sync_knowledge build_knowledge_text query_knowledge "
            "prefer_named_entity_hits list_knowledge_plugins get_manual_knowledge_list "
            "get_manual_knowledge_detail search_manual_knowledge add_knowledge_document "
            "add_manual_knowledge_to_db update_manual_knowledge_in_db delete_manual_knowledge_from_db "
            "delete_knowledge_document iter_export_manual_knowledge import_manual_knowledge "
            "deep_reconcile_manual_knowledge reconcile_manual_knowledge"
        )),
        ("ai_core.database.models.AIKnowledgeChunk", trigger, (
            "ensure_table list_page list_by_doc get_by_id id_set iter_all upsert_many delete_doc "
            "delete_ids tags_list to_dict"
        )),
        ("ai_core.rag.reranker", trigger, (
            "reset_reranker rerank_results calibrate_rerank_score RemoteRerankerProvider._build_url"
        )),
        ("ai_core.rag.embedding_migration", trigger, (
            "is_collection_embedding_stale mark_collection_embedding_synced "
            "is_collection_pending_backfill clear_collection_pending_backfill"
        )),
        ("ai_core.register", trigger, "on_ai_register run_ai_register_hooks ai_tools find_tool_base"),
        ("sv.SV", trigger, "on_command"),
        ("ai_core.http_agent.protocol", http, (
            "build_http_agent_event encode_comment encode_sse error_response normalize_client_session "
            "not_found parse_group_id parse_sse_chunk session_id_for_key SseFrame"
        )),
        ("ai_core.http_agent.runtime", http, "make_capture_bot"),
        ("ai_core.http_agent.capture_bot.CaptureBot", http, (
            "commit_streamed_history enqueue_text_delta flush_text_delta receive_resp send send_option "
            "take_unsent_suffix target_send consume_streamed_text"
        )),
        ("ai_core.kits", kits, "_import_builtin_kits load_enabled_kits unload_all_kits"),
        ("ai_core.kits.registry", kits, (
            "get_kit list_kits enable_kit occupants_of slot_health clear_kits"
        )),
        ("ai_core.kits.compose", kits, "compose_dynamic_context"),
        ("ai_core.statistics.error_events", kits, "events_dir append_error_event read_error_events"),
        ("ai_core.statistics.manager.StatisticsManager", kits, "record_error"),
        ("ai_core.persona.placeholder_preview", kits, (
            "enabled_persona_names preview_persona active_placeholder_preview PersonaPlaceholderPreview "
            "PlaceholderPreviewData"
        )),
        ("ai_core.kits.scaffold.ScaffoldKit", kits, "inject_style"),
        ("ai_core.kits.memory", kits, "cog_scope_from_ctx format_retrieved_memory retrieve_query_for_search "
                                      "should_prefetch_memory"),
        ("ai_core.meme.filter.MemeFilter", meme, "check_and_filter"),
        ("ai_core.meme.normalize", meme, (
            "clear_outbound_meme_cache evict_outbound_meme_cache is_known_outbound_meme "
            "prepare_meme_image prepare_outbound_meme_bytes record_outbound_variant"
        )),
        ("ai_core.meme.library", meme, "ScoredMeme build_meme_index_text compute_lexical_score"),
    )


def _sdk_probes():
    plugin = "tests/contracts/plugins/sdk_plugin_contract.py"
    dialogue = "tests/contracts/messaging/command_dialogue_contract.py"
    service = "tests/contracts/services/service_read_contract.py"
    config = "tests/contracts/config/sdk_config_contract.py"
    ai = "tests/contracts/ai/sdk_ai_contract.py"
    state = "tests/contracts/runtime/runtime_views_contract.py"
    retired = "tests/contracts/runtime/lifecycle_registration_contract.py::registry_retirement"
    models = "tests/contracts/runtime/webconsole_contract.py::task_models"
    return (
        ("gscore_sdk", plugin, "Context Event MessageSegment Plugin TypedConfig meta_service"),
        ("gscore_sdk.plugin", plugin, (
            "Plugin meta_service get_registered_sdk_plugins get_local_meta_service unregister_sdk_plugin"
        )),
        ("gscore_sdk.plugin.Plugin", plugin, (
            "__init__ on_start_before on_start on_shutdown cron on_command on_fullmatch "
            "meta_service dispatch_service database attach_config build_catalog"
        )),
        ("gscore_sdk.context.Context", plugin, (
            "mode bot_id bot_self_id session_id rm send reply call_service"
        )),
        ("gscore_sdk.wire.messages.MessageSegment", plugin, "image text reply"),
        ("gscore_sdk.runtime.in_process.InProcessBackend", plugin, "send call_service"),
        ("gscore_sdk.context.Context", dialogue, "send_option receive_resp"),
        ("gscore_sdk.runtime.in_process.InProcessBackend", dialogue, "send_option receive_resp"),
        ("runtime_bridge.caller_resolve", plugin, "resolve_caller_plugin_name"),
        ("runtime_bridge.supervisor.PluginSupervisor", plugin, "call_plugin_service"),
        ("gscore_sdk.context.Context", service, "call_service"),
        ("gscore_sdk.plugin.Plugin", service, "meta_service dispatch_service"),
        ("gscore_sdk.runtime.in_process.InProcessBackend", service, "call_service"),
        ("runtime_bridge.supervisor.PluginSupervisor", service, "call_plugin_service"),
        ("gscore_sdk.plugin", retired, "get_registered_sdk_plugins get_local_meta_service"),
        ("gscore_sdk.plugin.Plugin", retired, "on_start_before on_start meta_service"),
        ("gscore_sdk.config", config, "ConfigField TypedConfig"),
        ("gscore_sdk.config.TypedConfig", config, "get set apply_patch reload save to_catalog_spec"),
        ("gscore_sdk.plugin.Plugin", config, "attach_config build_catalog"),
        ("gscore_sdk.plugin.Plugin", ai, "ai_tool replay_host_ai_tools dispatch_tool"),
        ("gscore_sdk.plugin", ai, "replay_in_process_sdk_ai_tools"),
        ("ai_core.startup", ai, "_init_plugin_ai_registers"),
        ("ai_core.register", ai, "unregister_aliases_of_plugin unregister_entities_of_plugin"),
        ("ai_core.entity_index", ai, "unregister_entities_for_plugin"),
        ("ai_core.skills.operations", ai, "unregister_plugin_skill_directories"),
        ("runtime_bridge.state", state, (
            "normalize_plugin_key coerce_bool_value parse_time_pair read_plugin_runtime_config "
            "write_plugin_runtime_config build_runtime_info_from_report"
        )),
        ("runtime_bridge.isolation_check", state, "check_all_plugins_isolation"),
        ("runtime_bridge.supervisor", state, "get_plugin_supervisor"),
        ("runtime_bridge.supervisor.PluginSupervisor", state, (
            "__init__ force_in_process set_force_in_process is_plugin_isolated should_boot_isolated"
        )),
        ("webconsole.ai_task_models_api", models, (
            "get_ai_task_models save_ai_task_model_graph set_ai_task_model clear_ai_task_model clear_all_ai_task_models"
        )),
        ("webconsole.provider_config_api", models, "set_task_config"),
    )


def current_probes(*, request_imports=None):
    """Do not transfer behavior evidence across native revisions."""
    from contracts.ai.ai_command_contract import probes as command_probes
    from contracts.ai.ai_content_contract import probes as content_probes
    from contracts.ai.ai_conversation_contract import probes as conversation_probes
    from contracts.ai.ai_curation_contract import probes as curation_probes
    from contracts.ai.ai_discovery_contract import probes as discovery_probes
    from contracts.ai.ai_binding_contract import probes as favorability_probes
    from contracts.ai.ai_ingestion_contract import probes as ingestion_probes
    from contracts.ai.ai_local_checks import probes as ai_local_probes
    from contracts.ai.ai_output_contract import probes as output_probes
    from contracts.ai.ai_persona_contract import probes as persona_probes
    from contracts.ai.ai_fts_contract import probes as lexical_probes
    from contracts.ai.ai_meme_store_contract import probes as meme_store_probes
    from contracts.ai.ai_meme_store_contract import library_probes
    from contracts.ai.ai_bulk_contract import probes as bulk_probes
    from contracts.ai.ai_bridge_contract import probes as bridge_probes
    from contracts.ai.ai_channel_contract import probes as channel_probes
    from contracts.ai.ai_bulk_contract import migration_probes
    from contracts.ai.ai_http_contract import probes as run_probes
    from contracts.ai.ai_task_state_contract import probes as task_probes
    from contracts.ai.ai_thread_handles_contract import probes as thread_probes
    from contracts.ai.ai_task_state_contract import turn_probes
    from contracts.storage.db_ports_contract import probes as db_probes
    from contracts.storage.sqlite_writes_contract import probes as retry_probes
    from contracts.plugins.import_layout_contract import probes as discovery_checks
    from contracts.runtime.worker_ports_contract import probes as port_probes
    from contracts.ai.ai_memory_writes_contract import probes as memory_writes_probes
    from contracts.ai.ai_cognition_contract import probes as nodes_probes
    from contracts.ai.ai_federation_contract import probes as federation_probes
    from contracts.ai.ai_planning_contract import probes as planning_probes
    from contracts.ai.ai_proactive_contract import probes as proactive_probes
    from contracts.ai.ai_retrieval_contract import probes as retrieval_probes
    from contracts.ai.ai_web_contract import search_probes
    from contracts.ai.ai_timeline_contract import probes as timeline_probes
    from contracts.ai.ai_web_contract import probes as web_probes
    from contracts.ai.ai_provider_contract import probes as wire_probes
    from contracts.storage.backup_archive_cases import PROBES as archive_probes
    from contracts.config.trace_metadata_contract import PROBES as trace_probes
    from contracts.services.resource_manager_contract import probes as manager_probes
    from contracts.config.private_settings_contract import probes as settings_probes
    from contracts.runtime.webconsole_contract import probes as scheduler_probes
    from contracts.integration.sdk_proxy_contract import probes as proxy_probes
    from contracts.messaging.sdk_triggers_contract import probes as sdk_trigger_probes

    registry = "tests/contracts/plugins/package_discovery_contract.py"
    card = "tests/contracts/accounts/upstream_account_contract.py"
    enrollment = "tests/contracts/mys/mys_domestic_enrollment_contract.py"
    database = "tests/contracts/storage/database_bind_contract.py"
    tables = "tests/contracts/storage/table_management_contract.py"
    traffic = "tests/contracts/storage/delivery_state_contract.py::traffic"
    archive = "tests/contracts/storage/delivery_state_contract.py::history_cache"
    resources = "tests/contracts/services/resource_download_contract.py"
    target = "tests/contracts/messaging/target_contract.py"
    reply = "tests/contracts/messaging/command_reply_contract.py"
    local = "tests/contracts/plugins/plugin_local_contract.py"
    drawing = "tests/contracts/media/image_tools_contract.py"
    stored = "tests/contracts/accounts/binding_snapshot_contract.py::stored_user"
    push = "tests/contracts/storage/push_model_contract.py"
    subscription = "tests/contracts/messaging/subscribe_contract.py"
    lifecycle = "tests/contracts/runtime/worker_restart_contract.py"
    surface = "tests/contracts/plugins/plugin_surface_contract.py"
    settings = "tests/contracts/config/config_contract.py"
    storage = "tests/contracts/config/config_manager_contract.py"
    ai = "tests/contracts/ai/ai_contract.py"
    web = "tests/contracts/runtime/app_life_contract.py"
    sign = "tests/contracts/accounts/sign_contract.py"
    help_api = "tests/contracts/media/help_contract.py"
    groups = (
        *_sdk_probes(),
        *sdk_trigger_probes(),
        *proxy_probes(),
        *settings_probes(),
        *scheduler_probes(),
        ("utils.cookie_manager.add_ck", "tests/contracts/mys/mys_empty_roles_contract.py", "deal_ck refresh_ck_by_uid_list"),
        *bridge_probes(),
        *channel_probes(),
        *migration_probes(),
        *run_probes(),
        *task_probes(),
        *thread_probes(),
        *turn_probes(),
        *db_probes(),
        *_player_read_probes(),
        *retry_probes(),
        *discovery_checks(),
        *port_probes(),
        *manager_probes(),
        *_transport_probes(),
        *archive_probes,
        *ai_local_probes(ai),
        *command_probes(),
        *content_probes(),
        *conversation_probes(),
        *curation_probes(),
        *discovery_probes(),
        *favorability_probes(),
        *ingestion_probes(),
        *planning_probes(),
        *output_probes(),
        *persona_probes(),
        *lexical_probes(),
        *meme_store_probes(),
        *library_probes(),
        *bulk_probes(),
        *memory_writes_probes(),
        *nodes_probes(),
        *federation_probes(),
        *search_probes(),
        ("ai_core.planning.outputs_fts", "tests/contracts/ai/ai_fts_contract.py", (
            "get_outputs_fts_store reconcile_outputs_fts_from_sql search_outputs_fts sync_artifact_expires "
            "sync_delete_docs sync_refresh_artifact_ids OutputsFtsStore.status OutputsFtsStore.search"
        )),
        ("ai_core.planning.models", "tests/contracts/ai/ai_fts_contract.py", "AIAgentArtifact.demote_prior_image_outputs"),
        *proactive_probes(),
        *retrieval_probes(),
        *timeline_probes(),
        *web_probes(),
        *wire_probes(),
        ("ai_core.autonomy.observer", "tests/contracts/ai/ai_binding_contract.py", "collect_bound_uids iter_bind_tables"),
        ("ai_core.configs.models", "tests/contracts/ai/ai_provider_contract.py", (
            "get_model_for_task get_model_by_full_name get_openai_model_by_name get_anthropic_chat_model_by_name "
            "get_gemini_model_by_name get_vertex_model_by_name get_model_fingerprint_for_task "
            "reset_shared_model_http_client reset_shared_model_http_client_by_full_name "
            "list_vertex_models list_provider_models"
        )),
        ("webconsole.provider_config_api", "tests/contracts/ai/ai_provider_contract.py", (
            "ProviderModelsProbeRequest VertexProbeRequest get_provider_presets get_provider_list "
            "create_default_config get_task_config create_or_update_config get_config_detail "
            "get_all_configs get_config_options copy_config delete_config probe_vertex_models probe_provider_models"
        )),
        ("ai_core.configs.openai_wire", "tests/contracts/ai/ai_provider_contract.py", (
            "AutoUsageOpenAIChatModel RecoveringOpenAIChatModel RecoveringOpenAIResponsesModel "
            "RecoveringOpenAIChatModel.prepare_request RecoveringOpenAIChatModel.request"
        )),
        ("ai_core.configs.anthropic_wire", "tests/contracts/ai/ai_provider_contract.py", "RecoveringAnthropicModel"),
        ("ai_core.planning.workspace", "tests/contracts/ai/ai_provider_contract.py", (
            "validate_raw_path_syntax is_protected_host_path"
        )),
        *trace_probes,
        ("security_manager", local, (
            "normalize_ip trusted_proxy_ips resolve_client_ip get_client_ip IPStatus "
            "SecurityManager sec_manager AuthRateLimiter auth_rate_limiter"
        )),
        ("security_manager.SecurityManager", local, "is_trusted is_banned record_failure record_success"),
        ("security_manager.AuthRateLimiter", local, "check record_failure record_success"),
        ("utils.api.ambr.utils", local, "GROW_CURVE_LIST WEAPON_GROW_CURVE PROP_MAP"),
        ("server.GsServer", reply, "on_bot_connect connect"),
        ("bot.Bot", reply, "send target_send receive_resp unsend logger"),
        ("bot", reply, (
            "BotConnectionState RecallCapabilityState button_row_num enable_buttons_platform "
            "enable_markdown_platform enable_Template_platform ism isb isc"
        )),
        ("segment.MessageSegment", reply, "image record file video node"),
        ("segment", "tests/contracts/messaging/message_contract.py", "pic_srv SERVER pclient IS_UPLOAD URL_MAP"),
        ("utils.sign.sign", sign, "sign_in sign_error single_daily_sign daily_sign"),
        ("utils.api.mys.sign_request.SignMysApi", sign, "get_sign_info get_sign_list mys_sign"),
        ("sv.SV", "tests/contracts/services/service_contract.py", "set enable disable"),
        ("sv.Plugins", "tests/contracts/services/service_contract.py", "set"),
        ("global_val", "tests/contracts/messaging/message_contract.py", "merge_dict get_global_val get_platform_val"),
        ("models", "tests/contracts/messaging/message_contract.py", (
            "Event Message MessageReceive MessageSend NODE_MAX_MEDIA format_node_preview normalize_node_items "
            "TraceContext HttpTraceContext TaskContext HttpTraceLife HttpTraceListItem HttpTraceLogLine "
            "HttpTraceDetail HttpTraceJsonlRecord"
        )),
        ("handler", "tests/contracts/messaging/inbound_adapter_contract.py", "decode_inbound_frame msg_process"),
        ("handler", surface, "count_data set_handle"),
        ("utils.database.startup", traffic, "import_database_models purge_uuid4_command_stats"),
        ("utils.database.auth_models", traffic, "WebUser"),
        ("utils.database.auth_models.WebUser", traffic, (
            "get_user_by_email create_user update_name update_user_info update_password update_avatar"
        )),
        ("sv.SV", surface, "on_meta"),
        ("global_val", surface, "mark_command_dirty get_platform_val"),
        ("global_val", traffic, (
            "global_val_path get_global_val get_platform_val mark_command_dirty load_all_global_val "
            "save_all_global_val save_global_val rollover_global_val "
            "get_sp_val trans_database_to_val clear_runtime_global_val save_bot_max_qps load_bot_max_qps"
        )),
        ("utils.database.global_val_models", traffic, (
            "CoreTraffic CoreDataSummary CoreDataAnalysis CoreDataSummary.get_all_bots "
            "CoreDataAnalysis.get_daily_command_totals CoreDataAnalysis.sum_user_commands_between "
            "CoreDataAnalysis.calculate_dashboard_metrics CoreDataAnalysis.upsert_command_counts"
        )),
        ("utils.database.global_val_models", surface, (
            "DataType Uuid4CandidateRow AnalysisRemainRow collect_uuid4_analysis_ids "
            "is_uuid4_command_name aggregate_remain_rows merge_type_aggs_to_patches"
        )),
        ("config.SelectOption", surface, "resolve"),
        ("config", storage, "STR_CONFIG INT_CONFIG LIST_CONFIG DICT_CONFIG BOOL_CONFIG"),
        ("data_store", storage, "core_path WEBCONSOLE_PATH DIST_PATH DIST_EX_PATH get_res_path"),
        ("day_jsonl_store", storage, (
            "INDEX_NAME COUNT_NAME shard_key day_dir legacy_jsonl_path parse_jsonl_line "
            "enqueue_day_jsonl flush_day_jsonl_writes drain_day_jsonl_writes "
            "ingest_jsonl_file last_record_in_file shard_files count_jsonl_lines "
            "iter_jsonl_records_reversed iter_day_list_records load_day_records "
            "load_day_record count_day_records purge_expired_days"
        )),
        ("utils.plugins_config.models", storage, "GSC GSCData GsStrConfig"),
        ("utils.plugins_config.gs_config", storage, (
            "GSC GSCData GsStrConfig ConfigSetManager.get_config ConfigSetManager.get_all_configs "
            "ConfigSetManager.list_available ConfigSetManager.exists ConfigSetManager.copy "
            "ConfigSetManager.delete ConfigSetManager.create_default ConfigSetManager.drop_cache "
            "ConfigSetManager.clear_cache StringConfig.write_config StringConfig.migrate_from"
        )),
        ("config", "tests/contracts/config/core_config_log_contract.py", "CONFIG_PATH OLD_CONFIG_PATH"),
        ("utils.playwright_autofix", "tests/contracts/plugins/plugin_local_contract.py",
         "ENV_AUTOFIX autoinstall_enabled ensure_chromium InstallResult"),
        ("utils.cookie_manager.qrlogin", "tests/contracts/mys/mys_api_surface_contract.py", "refresh qrcode_login"),
        ("utils.cookie_manager.add_ck", "tests/contracts/mys/mys_api_surface_contract.py", "pic_path"),
        ("supervisor", "tests/contracts/mys/mys_api_surface_contract.py", "Supervisor Supervisor.handle_signal"),
        ("utils.api.mys.base_request", "tests/contracts/mys/mys_api_surface_contract.py", "ssl_context"),
        ("utils.api.mys.pass_request", "tests/contracts/mys/mys_api_surface_contract.py", "ssl_context"),
        ("config.CoreConfig", "tests/contracts/config/core_config_log_contract.py",
         "get_config set_config lazy_set_config lazy_write_config update_config write_config"),
        ("logger", "tests/contracts/config/core_config_log_contract.py", (
            "LOG_PATH error_mark_path LOG_MODULE_EMOJI "
            "LogRecord LogEntry LEVEL_NUM_MAP IS_DEBUG_LOG format_callsite_processor reduce_message "
            "reduce_event_dict format_event_for_console colorize_brackets_processor highlight_plugin_processor "
            "add_plugin_origin_processor ensure_event_emoji_processor "
            "logger TraceCapableLogger TraceCapableBoundLogger handle_exceptions hl_plugin "
            "TraceCapableBoundLogger.trace TraceCapableBoundLogger.success "
            "strip_plugin_marks resolve_plugin_from_pathname format_origin_badge format_plugin_name_badge emoji_for_origin"
        )),
        ("i18n", "tests/contracts/config/core_config_log_contract.py", "LOG_MODULE_EMOJI"),
        ("help.model", help_api, "PluginHelp PluginSV"),
        ("help.utils", help_api, "ICON register_help clean_plugin_help plugins_help"),
        ("help.draw_new_plugin_help", help_api, (
            "ICON_PATH TEXT_PATH pic_quality calculate_string_length find_icon get_new_help"
        )),
        ("help.draw_plugin_help", help_api, "MICON_PATH DEFAULT_ICON pic_quality cx get_icon get_help"),
        ("help.draw_core_help", help_api, (
            "HELP_DATA help_mode get_help_data get_master_help_data draw_core_help"
        )),
        ("status.utils", help_api, "generate_y_ticks"),
        ("status.draw_status", help_api, (
            "TEXT_PATH THEME_COLOR HINT_COLOR BLACK GREY SE_COLOR draw_title draw_bar draw_badge "
            "draw_data_analysis1 draw_data_analysis2 draw_ring draw_hw_status_bar draw_curve "
            "draw_curve_img draw_bg draw_traffic_analysis"
        )),
        ("config.PluginConfigStore", "tests/contracts/accounts/profile_store_contract.py",
         "get_all get set mark_dirty save save_dirty save_all"),
        ("message_history.manager", surface, "register_node_media node_items_to_history"),
        ("message_history.cache", archive, (
            "cache_hours cache_enabled bind_loop payload_from_record enqueue purge_expired "
            "query_messages query_session_stats fetch_latest_rows cache_size CoreMessageCache "
            "CoreMessageCache.batch_insert CoreMessageCache.select_recent CoreMessageCache.select_by_id "
            "CoreMessageCache.select_expired_sessions "
            "CoreMessageCache.select_latest_by_ids CoreMessageCache.count_all CoreMessageCache.purge_before "
            "CoreMessageCache.clear_all CoreMessageCache.to_chat_message CoreMessageCacheSession "
            "CoreMessageCacheSession.bump CoreMessageCacheSession.select_stats CoreMessageCacheSession.rebuild"
        )),
        ("message_history.manager.HistoryManager", surface, (
            "resolve_resource_fallback attach_visual_digest lookup_visual_digests find_by_msg_id"
        )),
        ("ai_core.history_format", surface, (
            "history_to_prompt history_to_messages outbound_history_fields is_persona_speech "
            "extract_thread_handles note_thread_handle note_thread_handles_in_text noted_thread_handles "
            "remember_silence_handles"
        )),
        ("ai_core.agent_run.support", surface, "turn_reply_metadata"),
        ("ai_core.command_aside.capture", surface, "begin_capture end_capture current_command_key reply_shape note_outbound"),
        ("ai_core.persona.speaking_ctx", surface, "set_speaking_persona reset_speaking_persona get_speaking_persona"),
        ("ai_core.outbound", surface, "set_outbound_image_label reset_outbound_image_label get_outbound_image_label"),
        ("ai_core.configs.task_kinds", ai, (
            "AITaskKind register_ai_task_kind get_ai_task_kind list_ai_task_kinds is_fast_task_kind "
            "capability_agent_task_kind parent_task_kind"
        )),
        ("ai_core.configs.provider_config_manager", ai, (
            "get_provider_config provider_manager list_available_provider_configs is_provider_type"
        )),
        ("ai_core.configs.provider_router", ai, (
            "priority_for_create_by looks_like_provider_failure ProviderRouter ProviderRouter.is_available "
            "ProviderRouter.has_capacity ProviderRouter.mark_failure ProviderRouter.mark_success "
            "ProviderRouter.pick_route ProviderRouter.acquire_request_slot ProviderRouter.release_request_slot "
            "ProviderRouter.request_slot ProviderRouter.acquire ProviderRouter.release ProviderRouter.slot"
        )),
        ("ai_core.quota_guard", ai, (
            "classify_provider_error QuotaBreaker QuotaBreaker.configure QuotaBreaker.note_hit "
            "QuotaBreaker.is_open QuotaBreaker.remaining_break_seconds QuotaBreaker.should_notify "
            "QuotaBreaker.reset QuotaBreaker.clear"
        )),
        ("ai_core.configs.models", ai, (
            "parse_provider_config_name format_provider_config_name normalize_provider_config_name "
            "to_thinking_level to_request_method normalize_gemini_base_url provider_config_exists "
            "get_task_model_overrides save_task_model_overrides save_task_model_graph get_task_model_graph "
            "sync_saved_graph_slot list_active_provider_config_refs resolve_task_route get_config_name_for_task "
            "get_2nd_config_name_for_task get_max_concurrency_for_config get_model_config_by_full_name "
            "get_model_config_for_task get_model_fingerprint_for_task get_provider_for_task"
        )),
        ("utils.backup.backup_files", "tests/contracts/storage/backup_files_contract.py", "backup_file clear_path_all_file clean_log"),
        ("utils.backup.backup_core", "tests/contracts/storage/backup_files_contract.py", "remove_old_backups"),
        ("utils.backup.zip_manifest", "tests/contracts/storage/backup_files_contract.py", (
            "BACKUP_MANIFEST_NAME MANIFEST_FORMAT MANIFEST_FORMAT_VERSION parse_manifest"
        )),
        ("utils.backup.restore", "tests/contracts/storage/backup_files_contract.py", (
            "validate_entry_name init_upload upload_session append_upload_chunk complete_upload"
        )),
        ("utils.backup.dir_stats", "tests/contracts/storage/backup_files_contract.py", (
            "SKIP_DIR_NAMES dir_stats clear_dir_stats_cache"
        )),
        ("server", registry, (
            "get_plugin_import_memory normalize_name GsServer.cached_import "
            "check_pyproject process_dependencies installed_dependencies refresh_installed_dependencies "
            "has_pending_installs flush_pending_installs package_index_url build_dep_install_cmd"
        )),
        ("webconsole.app_app", registry, "app"),
        ("webconsole.plugin_page", registry, (
            "register_plugin_page unregister_plugin_pages clear_plugin_pages get_plugin_page "
            "list_plugin_pages pages_for_plugin spec_to_public resolve_page_file api_ok api_fail "
            "PluginAPI.get PluginAPI.post PluginAPI.put PluginAPI.patch PluginAPI.delete"
        )),
        ("plugin_package_finder", registry, "install_plugin_package_finder"),
        ("server.GsServer", "tests/contracts/services/gss_contract.py", "on_bot_connect send broadcast"),
        ("bot._Bot", "tests/contracts/services/gss_contract.py", "wait_task target_send"),
        ("utils.plugins_config.button_action", settings, (
            "ButtonReport ButtonReport.update ButtonReport.state register_config_button "
            "running_task start_button read_button"
        )),
        ("utils.plugins_config.gs_config", settings, (
            "ConfigSetManager.get_config ConfigSetManager.get_config_dict "
            "StringConfig.set_button_state StringConfig.set_config StringConfig.get_config "
            "StringConfig.get_raw_config StringConfig.migrate_from StringConfig.__init__ "
            "core_plugins_config pic_upload_config send_pic_config log_config pic_gen_config "
            "sp_config database_config message_cache_config status_config bm_config backup_config"
        )),
        ("utils.secret_mask", settings, (
            "is_secret_key_name looks_masked mask_secret_value mask_mapping unmask_against"
        )),
        ("utils.cookie_manager.add_ck", "tests/contracts/accounts/account_refresh_contract.py",
         "get_ck_by_all_stoken get_ck_by_stoken refresh_ck_by_uid_list"),
        ("buildin_plugins.core_command.user_login", "tests/contracts/accounts/account_refresh_contract.py",
         "send_refresh_all_ck_msg send_refresh_ck_msg"),
        ("handler", surface, "get_user_pml msg_process RM handle_event handle_meta_event run_inbound_event"),
        ("utils.zip_safe", surface, "UnsafeArchiveError stream_to_file extract_zip_safe single_root remove_tree"),
        ("utils.colortext.color", surface, "Color ConvertableColor check_if_color"),
        ("utils.colortext.ColorText", surface, "ColorText ColorTextGroup TextBuffer split_ctg split_ep"),
        ("utils.api.mys.pass_request.PassMysApi", surface, "_pass _upass"),
        ("utils.api.mys.pass_request", surface, "BaseMysApi"),
        ("utils.api.mys.sign_request", surface, "GsUser"),
        ("utils.api.mys.account_request.AccountMysApi", surface, "_extract_exchange_token"),
        ("utils.cooldown", surface, "CooldownTracker CooldownTracker.is_on_cooldown"),
        ("utils.resource_manager", surface, "RM ResourceManager"),
        ("utils.resource_manager.ResourceManager", surface, (
            "register register_audio register_video register_file unregister has peek get_raw get resource_count "
            "start_cleanup_loop stop_cleanup_loop pin_group_image count_pinned_groups"
        )),
        ("utils.message", surface, "send_diff_msg send_msg_to_master"),
        ("utils.image.qrcode", surface, "make_qrcode"),
        ("utils.image.image_tools", drawing, (
            "crop_center_img easy_alpha_composite draw_text_by_line CustomizeImage draw_pic_with_ring "
            "get_color_bg get_event_avatar get_avatar_with_ring get_qq_avatar get_qqgroup_avatar get_pic "
            "draw_center_text_by_line CustomizeImage.get_image CustomizeImage.get_dominant_color "
            "CustomizeImage.get_bg_color CustomizeImage.get_text_color CustomizeImage.get_char_color "
            "CustomizeImage.get_char_high_color CustomizeImage.get_bg_detail_color CustomizeImage.get_highlight_color"
        )),
        ("utils.image.image_tools", registry, "BG_PATH TEXT_PATH"),
        ("utils.image.convert", drawing, "get_str_size str_lenth get_height text2pic number_to_chinese"),
        ("utils.fonts.fonts", drawing, "core_font"),
        ("utils.image.utils", drawing, "sget"),
        ("utils.image.image_tools", surface, (
            "change_ev_image_to_bytes image_to_base64 normalize_image_to_url_or_data get_font_x "
            "shift_image_hue easy_paste"
        )),
        ("utils.image.image_io", surface, (
            "provider_prefers_binary_image image_bytes_to_provider_part to_provider_image_content "
            "adapt_messages_images_for_model "
            "decode_local_or_inline_image_bytes reencode_image normalize_inline_image bytes_to_data_uri "
            "slice_large_image_for_vision not_image_error_message"
        )),
        ("sv", surface, (
            "Plugins.__eq__ Plugins.__hash__ Plugins.__new__ SV.__new__ SV._on "
            "get_plugin_prefix get_plugin_prefixs get_plugin_force_prefix get_plugin_force_prefixs "
            "get_plugin_available_prefix"
        )),
        ("ai_core.hooks.registry", surface, (
            "on_agent_hook hooks_for hooks_registered hook_count list_hooks drop_hooks_for_module drop_hooks_for_kit"
        )),
        ("ai_core.hooks.dispatch", surface, "hooks_enabled should_fire fire_hooks"),
        ("ai_core.hooks.points", surface, "AgentHookPoint HOOK_POINT_SPECS spec_for"),
        ("ai_core.hooks.models", surface, "HookRegistration.matches HookCapabilityError AgentHookContext"),
        ("ai_core.hooks.models.AgentHookContext", surface, (
            "user_id group_id bot_id bot_self_id spec set_context_block stash_retrieved set_intent "
            "set_has_actionable append_user_hint hint_text ensure_tools drop_tools abort silence"
        )),
        ("ai_core.hooks.markers", surface, "is_hook_hint format_hint"),
        ("ai_core.kits", surface, "load_enabled_kits unload_all_kits"),
        ("ai_core.kits.registry", surface, (
            "get_kit register_agent_kit enable_kit disable_kit disable_slot list_kits slot_health "
            "occupants_of kits_for_slot resolve_slot_config clear_kits KitSlotError"
        )),
        ("ai_core.kits.base", surface, "AgentKit.unregister KIT_SLOTS join_named_blocks is_known_block"),
        ("ai_core.kits.compose", surface, "compose_dynamic_context join_blocks"),
        ("webconsole", surface, "PageSchema GsAdminModel site"),
        ("webconsole.mount_app", surface, (
            "UserDatabase GroupDatabase SubscribeAdmin get_legacy_mihoyo_admins __getattr__ "
            "Site.register_admin Site.unregister_plugin_admins"
        )),
        ("ai_core.resource", ai, "relative_session_log_path MEM_DB_URL AI_SESSION_LOGS_PATH"),
        ("ai_core.configs.ai_config", ai, "ai_config"),
        ("ai_core.models", ai, "KnowledgePoint ImageEntity ToolContext"),
        ("ai_core.register", ai, "ai_tools ai_entity ai_image ai_alias get_all_tools get_aliases_for_scope"),
        ("ai_core.trigger_bridge", ai, (
            "ai_return run_trigger_via_mockbot MockBot MockBot.send MockBot.reply "
            "MockBot.send_option MockBot.receive_resp"
        )),
        ("ai_core.agent_node.models", ai, "AgentNode compose_task_prompt compose_plain_session_prompt"),
        ("ai_core.agent_node.registry", ai, (
            "register_agent_node unregister_agent_node unregister_nodes_of_plugin get_node list_nodes "
            "resolve_node match_capability_node parse_capability_agent_spec owning_nodes_of_tools "
            "format_capability_roster"
        )),
        ("ai_core.agent_node.tool_packs", ai, (
            "register_tool_pack list_static_packs resolve_pack_tool_names has_dynamic_pack"
        )),
        ("ai_core.agent_node.tool_scope", ai, (
            "ToolScope.from_spec ToolScope.plugin_enabled ToolScope.is_open parse_enabled_tools_spec "
            "get_tool_scope tool_catalog"
        )),
        ("ai_core.memory.scope", ai, "ScopeType make_scope_key self_scope_key scope_key_for_conversation"),
        ("ai_core.memory.config", ai, "memory_config MemoryConfig.window_max_messages"),
        ("ai_core.mcp.config_manager", ai, "format_mcp_tool_id parse_mcp_tool_id"),
        ("ai_core.mcp.node_profile", ai, "mcp_node_id mcp_desc_origin"),
        ("ai_core.mcp.profile_generator", ai, "get_profile_status schedule_profile_generation"),
        ("ai_core.capability_agents.persistence", ai, (
            "save_mcp_overlay load_mcp_overlay delete_mcp_overlay"
        )),
        ("ai_core.rag", ai, "query_knowledge"),
        ("ai_core.rag.knowledge", ai, "sync_knowledge"),
        ("ai_core.register", surface, (
            "on_ai_register has_pending_ai_register_hooks run_ai_register_hooks "
            "unregister_ai_register_hooks_of_plugin run_tool_check_func add_manual_knowledge "
            "update_manual_knowledge delete_manual_knowledge get_manual_entity get_manual_entities"
        )),
        ("ai_core.tool_health", surface, (
            "record_tool_failure is_tool_frozen get_tool_health_snapshot record_tool_success"
        )),
        ("ai_core.entity_index", surface, (
            "register_entity_surface lookup_surface EntityRef.canonical_for EntityRef.is_ambiguous "
            "find_entities_in_text get_entity_index clear_entity_index"
        )),
        ("ai_core.schema_brief", surface, "make_schema_brief"),
        ("ai_core.rag.embedding_registry", surface, (
            "EmbeddingProviderEntry register_embedding_provider get_external_provider "
            "list_external_providers list_embedding_providers"
        )),
        ("ai_core.rag.embedding.base.EmbeddingProvider", surface, "embed embed_single supports"),
        ("ai_core.rag.embedding.factory", surface, "get_embedding_provider reset_embedding_provider"),
        ("ai_core.rag.embedding.openai.OpenAIEmbeddingProvider", surface, (
            "dimension max_input_tokens supported_modalities"
        )),
        ("ai_core.rag.base", surface, (
            "get_dimension get_strict_dimension ensure_embedding_dimension get_point_id calculate_hash "
            "init_embedding_model"
        )),
        ("utils.plugins_update._plugins", registry, (
            "check_plugin_exist check_plugins get_local_plugins_list has_hot_reload_conflict "
            "InstallResult is_locked_install_failure extract_update_failure check_retcode handle_install_result "
            "is_install_dep is_reload async_check_plugins check_status _normalize_repo_approval_key "
            "_is_third_party_repo_approved _is_mirror_not_synced_error _parse_git_error "
            "BundleInstallItem BundleInstallResult bundle_result_to_dict "
            "resolve_plugin_name get_plugin_commit resolve_plugin_register_name "
            "PluginInstallError ZipInstallResult"
        )),
        ("utils.plugins_update.git_update", registry, (
            "CommitInfo GitStatusInfo _parse_commit_line _meta_to_status _resolve_plugin_path "
            "get_current_commit get_git_status get_local_commits get_remote_commits get_all_plugins_status"
        )),
        ("utils.plugins_update.utils", registry, "start_venv check_start_tool"),
        ("utils.plugins_update.install_plan", registry, (
            "parse_store_entry_deps has_post_clone_manifest_delta fetch_remote_manifest "
            "lookup_store_plugin build_store_map_from_raw load_store_map topo_sort_plugins "
            "build_install_plan build_plan_from_local_dir build_installed_plugin_dependencies "
            "find_plugin_dependents count_plugin_dep_gaps install_plan_to_dict dependencies_snapshot_to_dict "
            "dependents_to_dict dep_to_dict target_to_dict"
        )),
        ("utils.plugins_update.git_mirror", surface, (
            "build_mirror_url detect_mirror get_all_plugins_git_info get_available_mirrors "
            "get_current_mirror_config get_current_mirror_mode get_plugin_git_info get_remote_url "
            "set_all_plugins_mirror set_all_plugins_mirror_detailed set_plugin_mirror set_plugin_mirror_detail"
        )),
        ("utils.html_render", surface, (
            "init_html_fontconfig register_html_font get_registered_html_fonts unregister_html_fonts "
            "render_html_to_bytes render_md_to_bytes render_text_to_bytes"
        )),
        ("utils.html_render.table_rewrite", surface, "rewrite_tables_for_takumi"),
        ("utils.html_render.mermaid_ink", surface, "adapt_mermaid_svg"),
        ("utils.html_render.im_templates", surface, " ".join(
            prefix + card + "_card" for prefix in ("", "render_")
            for card in "summary ranking comparison quote metrics notice steps code weather news board".split()
        )),
        ("trigger", "tests/contracts/messaging/trigger_contract.py", (
            "gap_chars dispatch_sort_key Trigger.check_command Trigger.get_command "
            "Trigger.gap_positions Trigger.trie_head"
        )),
        ("trigger_index", lifecycle, (
            "TriggerIndex TriggerIndex.candidates TriggerIndex.owner_of get_trigger_index reset_trigger_index"
        )),
        ("trigger", lifecycle, "bump_registry_version registry_version"),
        ("sv", lifecycle, "modify_func"),
        ("sv.SV", lifecycle, (
            "on_command on_prefix on_fullmatch on_keyword on_suffix on_regex on_message on_meta on_file"
        )),
        ("bot", lifecycle, "BotConnectionState RecallCapabilityState"),
        ("bot", target, "message_list_to_str"),
        ("bot.Bot", target, (
            "send target_send receive_resp receive_mutiply_resp get_instances get_mutiply_instances "
            "get_mutiply_map set_event set_mutiply_event wait_for_key "
            "release_single_waiter release_mutiply_waiter release_waiters"
        )),
        ("bot.Bot", lifecycle, (
            "reset_text_stream enqueue_text_delta flush_text_delta take_unsent_suffix "
            "discard_streamed_preview commit_streamed_history ban unsend"
        )),
        ("buildin_plugins.core_command.core_restart.restart", lifecycle, (
            "restart_genshinuid restart_guard_path record_restart_and_allow "
            "parse_restart_timestamps filter_restart_timestamps"
        )),
        ("utils.database.models", lifecycle, "GsBind GsUser GsUID GsPush GsCache"),
        ("utils.database._legacy_mihoyo_models", push, "GsBind GsCache GsUID GsUser GsPush"),
        ("utils.database.base_models.Push", push, "select_data_by_uid"),
        ("utils.database.config_switch", push, "set_database_value"),
        ("server", lifecycle, "on_core_start on_core_shutdown"),
        ("supervisor", lifecycle, "is_supervised normalize_exit_code should_respawn RESTART_EXIT_CODE"),
        ("supervisor", registry, (
            "pending_dep_sync_path has_pending_dep_sync mark_pending_dep_sync clear_pending_dep_sync "
            "worker_command dependency_sync_command"
        )),
        ("startup_info", "tests/contracts/runtime/lifespan_contract.py::startup_order", "CoreStartupInfo core_startup_info"),
        ("server", "tests/contracts/runtime/lifespan_contract.py::startup_order", "on_core_start_before core_start_before_execute"),
        ("app_life", web, "app"),
        ("aps", "tests/contracts/runtime/scheduler_contract.py", (
            "Job scheduler job_defaults misfire_grace_time start_scheduler shutdown_scheduler "
            "get_all_aps_job add_scheduled_job remove_repeat_job _get_trigger_description"
        )),
        ("aps", "tests/contracts/runtime/scheduler_timing_contract.py", "scheduler shutdown_scheduler"),
        ("web_app", web, "app"),
        ("web_cors_middleware", web, (
            "normalize_cors_origin parse_web_cors_origins load_web_cors_origins WebCorsMiddleware"
        )),
        ("utils.cookie_manager.qrlogin", web, "get_qrcode_base64"),
        ("utils.image.utils", web, "sget"),
        ("status.plugin_status", web, "register_status"),
        ("utils.database.models.Subscribe", subscription, "ensure_owner send"),
        ("subscribe", subscription, "GroupTask PrivTask GsCoreSubscribe"),
        ("utils.boardcast.models", subscription, "BoardCastMsg BoardCastMsgDict"),
        ("utils.boardcast.send_msg", subscription, "send_board_cast_msg"),
        ("subscribe.GsCoreSubscribe", subscription, (
            "add_subscribe get_subscribe delete_subscribe update_subscribe_message "
            "update_subscribe_data muti_task _to_dict"
        )),
        ("handler", subscription, "_record_inbound_history"),
        ("message_history.manager", subscription, "get_history_manager"),
        ("message_history.manager.MessageRecord", subscription, "to_dict from_dict"),
        ("message_history.manager.HistoryManager", subscription, (
            "add_message get_history get_history_count get_tail get_before head_seq records_after "
            "find_by_seq find_by_msg_id attach_msg_id mark_command_hit is_command_hit search_recent_for_cognition "
            "clear_history delete_session list_sessions pick_active_ws_bot_id resolve_session_identity resolve_ws_bot_id"
        )),
        ("message_history.link", subscription, "bind_outbound reset_outbound current_outbound"),
        ("message_history.link.EventLink", subscription, "to_dict from_dict"),
        ("message_history.segments", subscription, "segments_from_event segments_from_messages segments_preview"),
        ("message_history.hub", subscription, "get_history_hub"),
        ("message_history.hub.HistoryHub", subscription, "bind_loop subscribe unsubscribe publish"),
        ("utils.download_resource.download_core", resources, (
            "parse_autoindex_names download_all_file download_atag_file NOW_SPEED_TEST"
        )),
        ("utils.download_resource.download_file", resources, "get_data_from_url"),
        ("utils.database.bind", database, (
            "register_plugin_database unregister_plugin_database get_database_bind "
            "iter_database_binds iter_live_sqlite_paths is_registered_live_sqlite_sidecar run_migration_statements"
        )),
        ("utils.database.bind.DatabaseBind", database, (
            "make_base_model belongs_to_plugin has_pending_tables has_pending_migrations needs_setup "
            "owned_write_session init create_tables run_migrations dispose with_read_session with_session "
            "with_session_budget read_session write_session async_maker"
        )),
        ("utils.database.write_gate.SqliteWriteGate", database, "hold"),
        ("utils.database.admin_api", database, (
            "get_plugin_databases get_table_info get_table_data create_record update_record delete_record iter_table_csv"
        )),
        ("utils.database.csv_import", database, "import_table_csv apply_import_rows"),
        ("utils.database.base_models", tables, "sqlite_consistent_snapshot apply_pending_db_restore"),
        ("utils.database.startup", tables, "move_database"),
        ("webconsole.mount_app", tables, "Site.register_admin get_caller_plugin_name"),
        ("utils.database.admin_api", tables, (
            "ColumnInfo.to_dict DatabaseTableInfo.to_dict PluginDatabaseInfo.to_dict PaginatedData.to_dict "
            "get_all_plugin_databases get_plugin_databases get_table_info csv_cell encode_csv_rows "
            "iter_table_csv get_table_data create_record update_record delete_record"
        )),
        ("utils.database.csv_import", tables, (
            "ImportCounts.to_dict import_error_text decode_csv_bytes prepare_import_rows "
            "import_fields apply_import_rows import_table_csv"
        )),
        ("utils.database.models.CoreGroup", database, "update_group_counts"),
        ("utils.api.utils", database, "cache_data"),
        ("utils.cache", "tests/contracts/mys/mys_cache_contract.py", "gs_cache CACHE IMAGE_CACHE"),
        ("utils.api.minigg.request", "tests/contracts/services/public_api_contract.py::minigg", (
            "MINIGG_AUDIO_URL MINIGG_URL MINIGG_MAP_URL minigg_request"
        )),
        ("utils.database.base_models", database,
         "init_database DatabaseWriteTimeout get_all_table_ddl get_simple_schema_info"),
        ("utils.database.startup", database, (
            "prepare_registered_plugin_databases has_pending_plugin_databases init_plugin_databases "
            "ensure_core_database_tables create_core_tables trans_adapter dispose_plugin_databases"
        )),
        ("utils.backup.hints", database, (
            "register_backup_path unregister_backup_paths hint_for hints_under get_backup_hints "
            "merge_backup_dir apply_default_hints ensure_default_backup_hints"
        )),
        ("utils.backup.backup_core", database, "resolve_backup_src backup_dir_covers_path"),
        ("utils.database.base_models.Bind", database,
         "insert_uid switch_uid_by_game get_uid_list_by_game"),
        ("utils.database.base_models.BaseIDModel", database, "batch_insert_data_with_update"),
        ("utils.database.base_models.User", stored, (
            "select_data_by_uid get_user_attr get_user_attr_by_uid get_user_attr_by_user_id mark_invalid "
            "get_user_cookie_by_uid get_user_cookie_by_user_id get_user_stoken_by_uid get_user_stoken_by_user_id "
            "user_exists cookie_validate delete_user_data_by_uid"
        )),
        ("utils.database.base_models.BaseBotIDModel", stored, "update_data_by_uid_without_bot_id"),
        ("utils.database.base_models.BaseIDModel", stored, "full_insert_data"),
        ("utils.api.mys.base_request.BaseMysApi", enrollment, "ck_in_new_device"),
        ("utils.api.mys.account_request.AccountMysApi", enrollment, "get_stoken_by_login_ticket"),
        ("utils.cookie_manager.add_ck", enrollment,
         "deal_ck _deal_ck build_cn_account_cookie get_all_bind_uid get_ck_by_stoken refresh_ck_by_uid_list"),
        ("buildin_plugins.core_command.user_login", enrollment, "send_add_ck_msg send_refresh_ck_msg"),
        ("utils.api.mys.account_request.AccountMysApi", "tests/contracts/mys/mys_game_cookie_contract.py::mys_game_session",
         "get_stoken_by_game_token get_cookie_token_by_stoken"),
        ("utils.api.mys.account_request.AccountMysApi", "tests/contracts/mys/mys_game_cookie_contract.py",
         "get_cookie_token get_cookie_token_by_game_token"),
        ("utils.api.mys.request.MysApi", "tests/contracts/mys/mys_game_cookie_contract.py::mys_game_session", "get_mihoyo_bbs_info"),
        ("utils.api.mys.account_request.AccountMysApi", "tests/contracts/mys/mys_passport_contract.py",
         "get_cookie_token_by_stoken_cn exchange_hyp_stoken_to_bbs_stoken _parse_stoken_fields"),
        ("utils.api.mys.base_request.BaseMysApi", "tests/contracts/mys/mys_device_contract.py",
         "device_login_and_save"),
        ("utils.cookie_manager.add_fp", "tests/contracts/mys/mys_device_contract.py::mys_device_binding", "deal_fp"),
        ("buildin_plugins.core_command.user_login", "tests/contracts/mys/mys_device_contract.py::mys_device_binding",
         "send_add_device_msg"),
        ("meta_plugins", registry, (
            "add_meta_register_hook remove_meta_register_hook add_meta_unregister_hook "
            "remove_meta_unregister_hook require import_api register_meta_plugin unregister_meta_plugin "
            "bind_meta_plugin_facade list_meta_plugins"
        )),
        ("plugin_registry.registry.LocalPluginRegistry", registry, (
            "get find_by_identifier mark_load_result refresh_entry_sync list_cached refresh_all seed_sync "
            "list_plugins get_commit reclassify_with_store record_probe_result probe_target probe_mirrors "
            "ensure_store_catalog_loaded has_store_catalog catalog"
        )),
        ("plugin_registry.models", registry, (
            "PluginGitMeta MirrorProbeResult probe_ttl probe_to_dict meta_to_disk_view"
        )),
        ("plugin_registry.source", registry, (
            "build_store_catalog classify_git_source resolve_safe_mirror_target build_safe_mirror_url"
        )),
        ("plugin_registry.registry", registry, (
            "plugin_alias_keys detect_plugin_layout read_meta_plugin_info scan_disk_plugins "
            "is_valid_plugin_entry resolve_plugin_on_disk is_probe_fresh load_cached_store_links save_cached_store_links"
        )),
        ("plugin_registry.manifest", registry, (
            "parse_plugin_manifest_text try_parse_plugin_manifest_text read_plugin_manifest "
            "compare_plugin_version parse_dep_spec_list max_min_version"
        )),
        ("utils._mihoyo_compat", registry, (
            "get_core_mihoyo_api get_legacy_conflict_provides resolve_mihoyo_symbol "
            "resolve_mihoyo_sub_symbol reset_mihoyo_compat_warnings warn_mihoyo_compat "
            "legacy_pass_config_exists has_legacy_mihoyo_db_tables register_legacy_mihoyo_compat_on_startup "
            "register_legacy_mihoyo_compat_on_startup_async"
        )),
        ("utils.plugins_config.gs_config", registry, "_get_legacy_pass_config pass_config"),
        ("utils._mihoyo_compat", card, "ensure_legacy_mihoyo_tables"),
        *((f"utils.api.{name}", registry, "__getattr__")
          for name in ("akashadata", "ambr", "enka", "hakush", "hhw", "minigg", "mys")),
        ("utils.database._legacy_mihoyo_models", card, "GsBind GsUser"),
        ("utils.image.image_tools", card, "get_v4_footer add_footer"),
        ("buildin_plugins.core_command.core_user", card, "send_bind_card"),
        ("buildin_plugins.core_command.core_user.draw_user_card", card,
         "get_user_card get_keys get_class_name get_status_bool"),
        *_adapter_and_storage_probes(),
        *interface_samples(),
    )
    probes = {}
    if request_imports is not None:
        # Alias identity is exercised by the paired probe for exactly these
        # imports. No claim is made here about invocation of the endpoints.
        for module, aliases in request_imports.items():
            for alias in aliases:
                key = f"gsuid_core.utils.api.mys.{module}.{alias}"
                probes[key] = ["tests/contracts/mys/mys_request_types_contract.py"]
    for module, path, names in groups:
        package = module if module.partition(".")[0] == "gscore_sdk" else f"gsuid_core.{module}"
        for name in names.split():
            paths = probes.setdefault(f"{package}.{name}", [])
            if path not in paths:
                paths.append(path)
    return probes
