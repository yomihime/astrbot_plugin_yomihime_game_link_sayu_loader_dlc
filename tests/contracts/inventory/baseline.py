"""Behavior probes for the original 96cd7353 reference."""

import ast
from collections import defaultdict

from contracts.mys.mys_models_contract import declared_imports, model_samples, model_sources
from .sources import ROOT, parse


def probes_by_symbol(mys_dir=ROOT / "worker/plugin_mys_schema"):
    """Index a specific schema. The inventory CLI supplies its verified reference."""
    # An entry names the probe that exercises part of a symbol's surface.
    # It never promotes untested arguments or inherited APIs to verified status.
    probes = {
        "tests/contracts/messaging/trigger_contract.py": [
            "trigger.Trigger.check_command",
            "trigger.Trigger.get_command",
            "trigger.Trigger.gap_positions",
            "trigger.dispatch_sort_key",
        ],
        "tests/contracts/plugins/import_layout_contract.py::layout": [
            "server.GsServer.load_dir_plugins",
            "server.read_meta_plugin_info",
            "meta_plugins.require",
            "meta_plugins.provides_of",
            "meta_plugins.import_api",
            "meta_plugins.bind_meta_plugin_facade",
            "meta_plugins.unregister_meta_plugin",
            "meta_plugins.list_meta_plugins",
        ],
        "tests/contracts/messaging/message_contract.py": [
            "utils.image.convert.convert_img",
            "utils.image.convert.convert_img_sync",
            "models.normalize_node_items",
            "models.format_node_preview",
            "models.Event",
            "models.Message",
            "models.MessageSend",
            "models.MessageReceive",
            "models.TaskContext",
            "models.TaskContext.__post_init__",
            "models.TaskContext.__lt__",
            "models.TraceContext",
            "models.HttpTraceContext",
            "models.HttpTraceLife",
            "models.HttpTraceListItem",
            "models.HttpTraceDetail",
            "models.HttpTraceLogLine",
            "models.HttpTraceJsonlRecord",
            "message_models.Button",
            "models.Event.get_meta",
            "models.Event.session_id",
            "segment.MessageSegment",
            "segment.process_buttons",
            "segment.convert_message",
            "segment.to_markdown",
            "segment.markdown_to_template_markdown",
            "segment.check_same_buttons",
            "load_template.parse_button",
            "load_template.template_button_to_buttons",
            "global_val.get_global_val",
            "global_val.get_platform_val",
            "global_val.merge_dict",
        ],
        "tests/contracts/storage/sqlite_transaction_contract.py": [
            "utils.database.base_models.with_read_session",
            "utils.database.base_models.with_session",
            "utils.database.base_models.with_session_budget",
            "utils.database.base_models.DatabaseWriteTimeout",
            "utils.database.base_models.sqlite_gated_write",
            "utils.database.base_models.get_all_table_ddl",
            "utils.database.base_models.get_simple_schema_info",
            "utils.database.base_models.is_sqlite_backend",
            "utils.database.write_gate.SqliteWriteGate.hold",
            "utils.database.write_gate.WriteGateTimeout",
        ],
        "tests/contracts/storage/table_management_contract.py": [
            "webconsole.mount_app.Site.register_admin",
            "webconsole.mount_app.get_caller_plugin_name",
            *["utils.database.admin_api." + name for name in (
                "ColumnInfo.to_dict", "DatabaseTableInfo.to_dict", "PluginDatabaseInfo.to_dict",
                "PaginatedData.to_dict", "get_all_plugin_databases", "get_plugin_databases",
                "get_table_info", "csv_cell", "encode_csv_rows", "iter_table_csv", "get_table_data",
                "create_record", "update_record", "delete_record",
            )],
            *["utils.database.csv_import." + name for name in (
                "ImportCounts.to_dict", "import_error_text", "decode_csv_bytes",
                "prepare_import_rows", "import_fields", "apply_import_rows", "import_table_csv",
            )],
        ],
        "tests/contracts/accounts/binding_snapshot_contract.py::stored_user": [
            "utils.database.base_models.User.get_user_attr_by_uid",
            "utils.database.base_models.User.get_user_cookie_by_uid",
            "utils.database.base_models.User.get_user_stoken_by_uid",
            "utils.database.base_models.User.get_user_attr",
            "utils.database.base_models.User.get_user_attr_by_user_id",
            "utils.database.base_models.User.get_user_cookie_by_user_id",
            "utils.database.base_models.User.get_user_stoken_by_user_id",
            "utils.database.base_models.User.user_exists",
            "utils.database.base_models.User.cookie_validate",
            "utils.database.base_models.User.mark_invalid",
        ],
        "tests/contracts/storage/orm_contract.py": [
            "utils.database.models.CoreGroup.insert_group",
            "utils.database.models.CoreGroup.clean_repeat_group",
            "utils.database.models.CoreGroup.get_all_group",
            "utils.database.models.CoreGroup.get_all_group_list",
            "utils.database.models.CoreGroup.get_distinct_group_count",
            "utils.database.models.CoreTag.insert_tag",
            "utils.database.models.CoreTag.delete_tag",
            "utils.database.base_models.Bind",
            "utils.database.base_models.Bind.get_uid_list_by_game",
            "utils.database.base_models.Bind.switch_uid_by_game",
            "utils.database.base_models.BaseModel",
            "utils.database.base_models.User",
            "utils.database.startup.exec_list",
            "utils.database.models.GsUID.get_main_uid",
            "utils.database.models.GsUID.uid_exist",
            "utils.database.models.GsUID.update_data",
            "utils.database.base_models.BaseIDModel.get_gameid_name",
            "utils.database.base_models.BaseBotIDModel.update_data_by_uid",
            "utils.database.base_models.User.get_switch_open_list",
            "utils.database.base_models.BaseIDModel.base_select_data",
            "utils.database.base_models.User.select_data_by_uid",
            "utils.database.base_models.User.delete_user_data_by_uid",
            "utils.database.base_models.BaseBotIDModel.update_data_by_uid_without_bot_id",
            "utils.api.mys.base_request.BaseMysApi.get_uid",
            "utils.api.mys.base_request.BaseMysApi.get_ck",
            "utils.api.mys.base_request.BaseMysApi.get_stoken",
            "utils.api.mys.base_request.BaseMysApi.get_user_fp",
            "utils.api.mys.base_request.BaseMysApi.get_device_id",
            "utils.api.mys.base_request.BaseMysApi.get_user_device_id",
        ],
        "tests/contracts/media/image_tools_contract.py": [
            "utils.image.image_tools." + name
            for name in (
                "crop_center_img",
                "easy_alpha_composite",
                "draw_text_by_line",
                "CustomizeImage",
                "draw_pic_with_ring",
                "get_color_bg",
                "get_event_avatar",
                "get_avatar_with_ring",
                "get_pic",
            )
        ],
        "tests/contracts/mys/mys_account_contract.py": [
            "utils.api.mys.base_request.BaseMysApi.endpoint_request",
            "utils.api.mys.base_request.BaseMysApi.get_server_id",
            *("utils.api.mys.base_request.BaseMysApi." + method for method in (
                "check_os", "get_device_id", "get_seed", "generate_random_fp",
                "generate_seed", "generate_ID", "generate_model_name",
            )),
            "utils.api.mys.api.ApiEndpoint.get",
        ],
        "tests/contracts/delivery/player_delivery_contract.py": [
            "utils.api.mys.request.MysApi.get_mihoyo_bbs_info",
            "utils.api.mys.request.MysApi.get_daily_data",
        ],
        "tests/contracts/mys/mys_read_error_contract.py": [
            "utils.api.mys.base_request.BaseMysApi._mys_request",
            "utils.api.mys.base_request.BaseMysApi._mys_req_get",
        ],
        "tests/contracts/accounts/account_refresh_contract.py": [
            "utils.cookie_manager.add_ck.get_ck_by_all_stoken",
            "buildin_plugins.core_command.user_login.send_refresh_all_ck_msg",
            "utils.cookie_manager.add_ck.get_ck_by_stoken",
            "utils.cookie_manager.add_ck.refresh_ck_by_uid_list",
            "buildin_plugins.core_command.user_login.send_refresh_ck_msg",
        ],
        "tests/contracts/accounts/upstream_account_contract.py": [
            "utils.image.image_tools.get_v4_footer",
            "utils.image.image_tools.add_footer",
            "buildin_plugins.core_command.core_user.send_bind_card",
            *("buildin_plugins.core_command.core_user.draw_user_card." + name
              for name in ("get_user_card", "get_keys", "get_class_name", "get_status_bool")),
            "status.plugin_status.register_status",
            "status.plugin_status.plugins_status",
            "buildin_plugins.core_command.user_login.send_add_ck_msg",
        ],
        "tests/contracts/storage/cache_contract.py": [
            "utils.database.models.GsCache",
            "utils.database.base_models.User.get_random_cookie",
            *(
                "utils.database.base_models.Cache." + name
                for name in (
                    "select_cache_cookie", "insert_cache_data", "refresh_cache",
                )
            ),
        ],
        "tests/contracts/accounts/account_enumeration_contract.py": [
            "utils.database.base_models." + name
            for name in (
                "BaseBotIDModel.get_all_data",
                "Bind.get_all_uid_list_by_game",
                "Bind.get_group_all_uid",
                "User.get_all_user",
                "User.get_all_cookie",
                "User.get_all_stoken",
                "User.get_all_error_cookie",
                "User.get_all_push_user_list",
                "User.get_all_sign_user_list",
                "User.get_push_user_list",
                "User.get_sign_user_list",
            )
        ],
        "tests/contracts/mys/mys_cache_contract.py": ["utils.cache.gs_cache"],
        "tests/contracts/services/catalog_sources_contract.py::hakush": [
            "utils.api.hakush.models",
            *("utils.api.hakush.request." + name for name in (
                "get_hakush_char_list", "get_hakush_weapon_list",
                "get_hakush_char_data", "get_hakush_weapon_data",
            )),
        ],
        "tests/contracts/mys/mys_models_contract.py": [
            *model_samples(model_sources(mys_dir / "models")),
            "utils.api.mys.models", "utils.api.mys.api",
            "utils.api.mys.api.ApiEndpoint.__str__", "utils.api.mys.api.ApiEndpoint.has_cn",
            "utils.api.mys.api.ApiEndpoint.has_os",
            *(
                "utils.api.mys.api." + name.id
                for stmt in parse(mys_dir / "api.py").body
                if isinstance(stmt, ast.Assign)
                for name in stmt.targets if isinstance(name, ast.Name) and name.id.isupper()
            ),
        ],
        "tests/contracts/mys/mys_request_types_contract.py": [
            "utils.api.mys.base_request.GsUID", "utils.api.mys.base_request.GsUser",
            *("utils.api.mys.request.MysApi." + name for name in (
                "get_poetry_abyss_data", "get_season_post_data", "get_character",
                "get_character_list", "_normalize_character_list", "get_batch_compute_info",
            )),
            *(
                "utils.api.mys." + module + "." + alias
                for module, aliases in declared_imports(mys_dir).items()
                for alias in aliases
            ),
        ],
        "tests/contracts/messaging/subscribe_contract.py": [
            "utils.database.models.Subscribe.ensure_owner",
            "utils.database.models.Subscribe.send",
            "subscribe.GsCoreSubscribe",
            *("subscribe.GsCoreSubscribe." + name for name in (
                "add_subscribe", "get_subscribe", "delete_subscribe", "update_subscribe_message",
                "update_subscribe_data", "muti_task", "_to_dict",
            )),
        ],
        "tests/contracts/media/help_contract.py": [
            "help.model.PluginHelp",
            "help.model.PluginSV",
            "help.utils.register_help",
            "help.utils.clean_plugin_help",
            "help.utils.plugins_help",
            "help.draw_new_plugin_help.get_new_help",
            "help.draw_plugin_help.get_help",
            *("utils.error_reply." + name for name in (
                "UID_HINT", "MYS_HINT", "CK_HINT", "SK_HINT", "CHAR_HINT", "VERIFY_HINT",
                "UPDATE_HINT", "ERROR_CODE", "error_dict", "get_error", "get_error_img",
                "command_start", "TEXT_PATH",
            )),
            "utils.error_reply.draw_error_img",
            "utils.error_reply.get_error_type",
            "utils.image.convert.get_str_size",
            "utils.image.convert.text2pic",
            "utils.image.mys.bbs.soup_to_img",
            "utils.api.hhw.request.get_abyss_review",
        ],
        "tests/contracts/runtime/scheduler_contract.py": [
            "aps.get_all_aps_job",
            "aps.remove_repeat_job",
            "aps.add_scheduled_job",
            "aps.start_scheduler",
            "aps.shutdown_scheduler",
        ],
        "tests/contracts/ai/ai_contract.py": [
            "ai_core.resource",
            "ai_core.configs.ai_config.ai_config",
            "ai_core.models.KnowledgePoint", "ai_core.models.ImageEntity", "ai_core.models.ToolContext",
            "ai_core.rag.query_knowledge", "ai_core.rag.knowledge.sync_knowledge",
            *("ai_core.register." + name for name in (
                "ai_tools", "ai_entity", "ai_image", "ai_alias", "_ENTITIES", "_IMAGE_ENTITIES",
                "get_all_tools", "get_aliases_for_scope",
            )),
            *("ai_core.resource." + name for name in (
                "local_embedding_images", "PERSONA_PATH", "PROMPT_GROUP_PATH",
                "SKILLS_PATH", "FILE_PATH", "MEM_PATH", "MEM_DB_URL",
                "OPENAI_CONFIGS_PATH", "ANTHROPIC_CONFIGS_PATH", "GEMINI_CONFIGS_PATH",
                "MCP_CONFIGS_PATH", "MISC_PATH", "AI_SESSION_LOGS_PATH",
                "AI_SUBAGENT_LOGS_PATH", "AI_SESSION_IMAGES_PATH", "COMMAND_EXEC_PATH",
                "TOOLCHAIN_PATH",
            )),
            "utils.api.mys.tools.random_hex", "utils.api.mys.tools.random_text",
            "utils.api.mys.tools.md5",
        ],
        "tests/contracts/runtime/app_life_contract.py": [
            "app_life",
            "utils.cookie_manager.qrlogin.get_qrcode_base64",
        ],
        "tests/contracts/runtime/lifespan_contract.py::shutdown_event": ["shutdown.shutdown_event", "app_life.lifespan"],
        "tests/contracts/accounts/sign_contract.py": ["utils.sign.sign.sign_in"],
        "tests/contracts/accounts/player_json_contract.py": [
            "utils.api.mys.request.MysApi." + name for name in (
                "get_character_detail", "get_character_list", "get_character", "get_calendar_data",
                "get_achievement_info", "get_season_post_data", "get_calculate_info",
                "get_batch_compute_info",
            )
        ],
        "tests/contracts/mys/mys_initial_fingerprint_contract.py": [
            "utils.api.mys.base_request.BaseMysApi.get_user_fp",
            "utils.api.mys.account_request.AccountMysApi.get_authkey_by_cookie",
        ],
        "tests/contracts/mys/mys_device_contract.py::mys_device_binding": [
            "buildin_plugins.core_command.user_login.send_add_device_msg",
            "utils.cookie_manager.add_fp.deal_fp",
            "utils.database.base_models.BaseIDModel.full_insert_data",
            "utils.database.base_models.BaseIDModel.select_rows",
            "utils.api.mys.base_request.BaseMysApi.device_login_and_save",
            "utils.database.base_models.BaseModel.select_data_list",
            "utils.database.base_models.BaseIDModel.update_data_by_data",
            "utils.database.base_models.User.get_user_all_data_by_user_id",
        ],
        "tests/contracts/mys/mys_device_contract.py": [
            "utils.api.mys.base_request.BaseMysApi.device_login_and_save",
        ],
        "tests/contracts/mys/mys_history_contract.py": [
            "utils.api.mys.account_request.AccountMysApi.get_authkey_by_cookie",
            "utils.api.mys.request.MysApi.get_gacha_log_by_authkey",
            "utils.api.mys.base_request.BaseMysApi.get_stoken",
        ],
        "tests/contracts/mys/mys_role_cookie_contract.py": [
            "utils.api.mys.account_request.AccountMysApi.get_hk4e_token",
            "utils.api.mys.bbs_request.BBSMysApi.get_regtime_data",
            "utils.api.mys.bbs_request.BBSMysApi.get_draw_calendar",
            "utils.api.mys.request.MysApi.get_bs_index",
            "utils.api.mys.base_request.BaseMysApi.get_ck",
            "utils.api.mys.base_request.BaseMysApi.simple_mys_req",
            "utils.api.mys.base_request.BaseMysApi._mys_request",
        ],
        "tests/contracts/mys/mys_activity_contract.py::mys_fixed_get": [
            "utils.api.mys.request.MysApi.get_hard_challenge_data",
            "utils.api.mys.base_request.BaseMysApi.endpoint_request",
            "utils.api.mys.base_request.BaseMysApi._mys_request",
            "utils.api.mys.base_request.BaseMysApi.get_ck",
        ],
        "tests/contracts/mys/mys_activity_contract.py": [
            "utils.api.mys.sign_request.SignMysApi.get_sign_info",
            "utils.api.mys.sign_request.SignMysApi.get_sign_list",
            "utils.api.mys.base_request.BaseMysApi._mys_request",
            "utils.api.mys.base_request.BaseMysApi.get_ck",
        ],
        "tests/contracts/mys/mys_ledger_contract.py": [
            "utils.api.mys.sign_request.SignMysApi.get_award",
            "utils.api.mys.base_request.BaseMysApi._mys_request",
            "utils.api.mys.base_request.BaseMysApi.get_ck",
        ],
        "tests/contracts/mys/mys_game_cookie_contract.py::mys_game_session": [
            "utils.api.mys.account_request.AccountMysApi.get_cookie_token",
            "utils.api.mys.account_request.AccountMysApi.get_cookie_token_by_game_token",
            "utils.api.mys.account_request.AccountMysApi.get_stoken_by_game_token",
            "utils.api.mys.account_request.AccountMysApi.get_cookie_token_by_stoken",
            "utils.api.mys.account_request.AccountMysApi.get_cookie_token_by_stoken_cn",
            "utils.api.mys.request.MysApi.get_mihoyo_bbs_info",
            "utils.database.base_models.BaseModel.insert_data",
            "utils.database.base_models.User.get_user_cookie_by_user_id",
            "utils.database.base_models.User.get_user_stoken_by_user_id",
        ],
        "tests/contracts/mys/mys_game_cookie_contract.py": [
            "utils.api.mys.account_request.AccountMysApi.get_cookie_token",
            "utils.api.mys.account_request.AccountMysApi.get_cookie_token_by_game_token",
        ],
        "tests/contracts/accounts/starrail_roster_contract.py::starrail_profile": [
            *("utils.api.mys.base_request.BaseMysApi." + method for method in (
                "_mys_request", "simple_mys_req", "endpoint_request", "get_ck",
                "get_user_device_id", "get_user_fp",
            )),
            "utils.image.image_tools.get_event_avatar",
            "utils.image.convert.convert_img",
        ],
        "tests/contracts/accounts/starrail_roster_contract.py": [
            "utils.api.mys.api.ApiEndpoint.get",
            *("utils.api.mys.base_request.BaseMysApi." + method for method in (
                "_mys_request", "simple_mys_req", "endpoint_request", "get_ck",
                "get_user_device_id", "get_user_fp",
            )),
            "utils.image.image_tools.get_event_avatar",
            "utils.image.image_tools.draw_pic_with_ring",
            "utils.image.convert.convert_img",
        ],
        "tests/contracts/mys/mys_daily_card_contract.py": [
            "utils.database.models.GsUID.get_main_uid",
            "utils.api.mys.base_request.BaseMysApi.endpoint_request",
            "utils.api.mys.request.MysApi.get_daily_data",
            "utils.api.mys.sign_request.SignMysApi.get_sign_info",
            "utils.api.mys.base_request.BaseMysApi.get_user_device_id",
            "utils.api.mys.base_request.BaseMysApi.get_user_fp",
            "utils.image.image_tools.CustomizeImage.get_image",
            "utils.image.convert.convert_img",
        ],
        "tests/contracts/accounts/genshin_compute_contract.py": [
            "utils.api.mys.request.MysApi.get_batch_compute_info",
            "utils.api.mys.base_request.BaseMysApi.endpoint_request",
        ],
        "tests/contracts/accounts/genshin_role_records_contract.py": [
            "utils.api.mys.base_request.BaseMysApi.simple_mys_req",
            "utils.api.mys.base_request.BaseMysApi.endpoint_request",
            "utils.api.mys.request.MysApi.get_info",
            "utils.api.mys.request.MysApi.get_gcg_info",
            "utils.api.mys.request.MysApi.get_gcg_deck",
        ],
        "tests/contracts/mys/mys_cn_note_contract.py": [
            "utils.api.mys.base_request.BaseMysApi.simple_mys_req",
            "utils.api.mys.base_request.BaseMysApi.endpoint_request",
            "utils.api.mys.base_request.BaseMysApi.get_user_device_id",
            "utils.api.mys.base_request.BaseMysApi.get_user_fp",
            *("utils.api.mys.request.MysApi." + name for name in (
                "get_daily_data", "get_info", "get_gcg_info", "get_gcg_deck",
                "get_character_detail", "get_character", "get_calendar_data",
                "get_achievement_info", "get_season_post_data", "get_spiral_abyss_info",
            )),
        ],
        "tests/contracts/mys/mys_request_types_contract.py::mys_bbs": [
            "utils.api.mys.bbs_request.BBSMysApi.get_bbs_post_detail",
            "utils.api.mys.bbs_request.BBSMysApi.get_bbs_collection",
        ],
        "tests/contracts/runtime/pool_contract.py": [
            "pool.to_thread",
            "pool.run_in_thread_pool",
            "pool.shutdown_pools",
        ],
        "tests/contracts/messaging/inbound_adapter_contract.py": [
            "handler.handle_event",
            "handler.decode_inbound_frame",
        ],
        "tests/contracts/messaging/bot_identity_contract.py": [
            "models.MessageReceive.bot_self_id",
            "models.Event.WS_BOT_ID",
            "models.Event.real_bot_id",
            "models.Event.__hash__",
            "models.Event.__eq__",
        ],
        "tests/contracts/storage/cache_maintenance_contract.py": [
            "utils.database.base_models.Cache.delete_error_cache",
            "utils.database.base_models.Cache.delete_all_cache",
        ],
        "tests/contracts/storage/user_directory_contract.py::core_directory": [
            "utils.database.models.CoreUser." + name
            for name in (
                "get_all_user", "get_all_user_list", "get_distinct_user_count",
                "get_group_all_user", "get_group_all_user_count", "clean_repeat_user",
                "insert_user", "get_user_lang", "set_user_lang", "get_names_by_ids",
                "get_group_ids_for_user",
            )
        ],
        "tests/contracts/config/user_language_contract.py": [
            "bot.call_bot",
            "bot.Bot.get_lang",
            "bot.Bot.t",
            "utils.database.models.CoreUser.get_user_lang",
            "utils.database.models.CoreUser.set_user_lang",
            "utils.database.models.CoreUser.insert_user",
            "utils.database.models.CoreUser.get_group_ids_for_user",
            "utils.database.models.CoreUser.get_names_by_ids",
        ],
        "tests/contracts/services/public_api_contract.py::minigg": ["utils.api.minigg.request.minigg_request"],
        "tests/contracts/services/catalog_sources_contract.py::minigg_catalog": [
            "utils.api.minigg.request." + name
            for name in (
                "get_weapon_info", "get_weapon_costs", "get_weapon_stats",
                "get_character_info", "get_character_costs", "get_character_stats",
                "get_talent_info", "get_constellation_info", "get_others_info",
            )
        ],
        "tests/contracts/waves/waves_owner_preference_contract.py": ["bot.Bot.send_option"],
        "tests/contracts/config/core_config_log_contract.py": ["config.core_config", "logger.logger"],
        "tests/contracts/storage/data_path_contract.py": ["data_store.get_res_path"],
        "tests/contracts/support/native_contract.py": [
            "server.GsServer.load_plugin",
            "server.GsServer.cached_import",
            "server.on_core_start",
            "server.on_core_shutdown",
            "aps.scheduler",
            "sv.SV.on_fullmatch",
            "sv.SV.on_command",
            "handler.msg_process",
            "bot.Bot.send",
        ],
        "tests/contracts/services/service_contract.py": [
            "sv.SV.set",
            "sv.Plugins.set",
            "sv.SV.enable",
            "sv.SV.disable",
        ],
        "tests/contracts/messaging/sv_routing_contract.py": [
            "sv.get_plugin_available_prefix",
            "sv.get_plugin_prefixs",
            "trigger.registry_version",
        ],
        "tests/contracts/waves/waves_account_lookup_contract.py": ["utils.database.startup.trans_adapter"],
        "tests/contracts/waves/waves_binding_cleanup_contract.py": ["utils.database.base_models.Bind.delete_uid"],
        "tests/contracts/accounts/binding_upsert_contract.py": ["utils.database.base_models.BaseIDModel.batch_insert_data_with_update"],
        "tests/contracts/accounts/binding_contract.py": [
            "utils.database.models.GsBind",
            "utils.database.base_models.BaseIDModel.get_distinct_list",
            "utils.database.base_models.Bind.insert_uid",
            "utils.database.base_models.Bind.bind_exists",
            "utils.database.base_models.Bind.get_bind_group",
            "utils.database.base_models.Bind.get_bind_group_list",
            "utils.database.base_models.BaseIDModel.batch_insert_data",
            "utils.database.base_models.BaseIDModel.select_rows",
            "utils.database.base_models.BaseIDModel.data_exist",
            "utils.database.base_models.BaseIDModel.full_insert_data",
            "utils.database.base_models.BaseIDModel.update_data_by_data",
            "utils.database.base_models.BaseBotIDModel.update_data_by_xx",
            "utils.database.base_models.BaseIDModel.delete_row",
            "utils.database.base_models.BaseModel.insert_data",
            "utils.database.base_models.BaseModel.delete_data",
            "utils.database.base_models.BaseModel.select_data_list",
            "utils.database.api.get_uid",
            "utils.api.mys.base_request.BaseMysApi.get_overseas_device_id",
            "utils.api.mys.base_request.BaseMysApi.get_overseas_device_fp",
            *(
                "utils.cookie_manager.add_ck." + name
                for name in (
                    "get_account_id", "get_cookie_value", "serialize_cookie",
                    "get_persist_cookie_data", "is_overseas_account", "get_all_bind_uid",
                    "deal_ck", "draw_add_ck_pic", "_deal_ck_to_pic",
                )
            ),
            *("utils.database.utils." + name for name in ("SERVER", "SR_SERVER", "ZZZ_SERVER")),
            "utils.image.image_tools.get_status_icon",
            "utils.image.image_tools.get_v4_bg",
            "utils.database.base_models.Bind.delete_uid",
            "utils.database.base_models.Bind.switch_uid_by_game",
            "utils.database.base_models.Bind.get_uid_by_game",
            "utils.database.base_models.Bind.get_uid_list_by_game",
            "utils.database.base_models.BaseModel.update_data",
            "utils.database.base_models.BaseModel.select_data",
            "utils.database.base_models.BaseBotIDModel.update_data_by_uid_without_bot_id",
        ],
        "tests/contracts/storage/push_model_contract.py": [
            "utils.database.base_models.Push",
            "utils.database.base_models.Push.select_data_by_uid",
            "utils.database.config_switch.set_database_value",
        ],
        "tests/contracts/config/config_contract.py": [
            *("utils.secret_mask." + name for name in (
                "is_secret_key_name", "looks_masked", "mask_secret_value", "mask_mapping", "unmask_against",
            )),
        ] + [
            "utils.plugins_config.gs_config.StringConfig." + method
            for method in ("__init__", "get_config", "set_config", "get_raw_config")
        ] + [
            "utils.plugins_config.gs_config." + name
            for name in (
                "core_plugins_config", "pic_upload_config", "send_pic_config",
                "log_config", "pic_gen_config", "sp_config", "database_config",
                "message_cache_config", "status_config", "pass_config", "bm_config",
            )
        ],
        "tests/contracts/config/config_manager_contract.py": [
            "utils.plugins_config.gs_config.ConfigSetManager." + method
            for method in (
                "get_config", "get_all_configs", "list_available", "exists",
                "copy", "delete", "create_default", "drop_cache", "clear_cache",
            )
        ],
        "tests/contracts/accounts/profile_store_contract.py": [
            "config.PluginConfigStore." + method
            for method in ("get", "get_all", "set", "mark_dirty", "save", "save_dirty", "save_all")
        ],
        "tests/contracts/messaging/target_contract.py": [
            "bot.BotReceiveMode",
            "bot.Bot.receive_mode",
            "bot.message_list_to_str",
            "bot.Bot.send",
            "bot.Bot.target_send",
            "bot.Bot.receive_resp",
            "bot.Bot.receive_mutiply_resp",
            "bot.Bot.get_instances",
            "bot.Bot.get_mutiply_instances",
            "bot.Bot.get_mutiply_map",
            "bot.Bot.set_event",
            "bot.Bot.set_mutiply_event",
            "bot.Bot.wait_for_key",
        ],
        "tests/contracts/config/adapter_log_contract.py": [
            "bot.Bot.logger",
            *["gs_logger.GsLogger." + name for name in (
                "__init__", "get_msg_send", "_send", "info", "warning", "error", "success"
            )],
        ],
        "tests/contracts/plugins/package_discovery_contract.py": [
            "gss.gss",
            "server.GsServer",
            "server.GsServer.load_plugins",
            "server.GsServer.load_plugin",
            "server.GsServer.cached_import",
            "server.GsServer.bind_loaded_meta_plugin",
            "gss.load_gss",
            "server.GsServer.resolve_plugin_path",
            "server.GsServer.load_dir_plugins",
            "server.should_load_plugin",
        ],
        "tests/contracts/services/gss_contract.py": [
            "server.GsServer.on_bot_connect",
            "server.GsServer.send",
            "server.GsServer.broadcast",
        ],
        "tests/contracts/runtime/lifespan_contract.py::startup_order": ["server.on_core_start_before", "server.core_start_before_execute"],
        "tests/contracts/accounts/binding_snapshot_contract.py": ["utils.database.base_models.Bind.get_uid_by_game"],
        "tests/contracts/mys/mys_role_card_contract.py::mys_role_card_loader": [
            "utils.api.mys_api._MysApi", "utils.api.mys_api.gsconfig",
            "utils.api.mys.base_request.BaseMysApi.simple_mys_req_by_region",
            "utils.api.mys.base_request.BaseMysApi.simple_mys_req",
        ],
        "tests/contracts/mys/mys_live_exchange_contract.py": [
            "utils.api.mys.account_request.AccountMysApi.get_cookie_token_by_stoken",
            "utils.api.mys.account_request.AccountMysApi.get_stoken_by_login_ticket",
            "utils.api.mys.tools.generate_os_ds",
        ],
        "tests/contracts/mys/mys_exchange_arguments_contract.py": [
            "utils.api.mys.account_request.AccountMysApi.get_cookie_token_by_stoken",
            "utils.api.mys.account_request.AccountMysApi.get_cookie_token_by_stoken_cn",
            "utils.api.mys.account_request.AccountMysApi.get_all_token_by_stoken_os",
            "utils.api.mys.account_request.AccountMysApi.get_stoken_by_login_ticket",
        ],
        "tests/contracts/mys/mys_multi_exchange_contract.py": [
            "utils.database.models.GsUID.get_main_uid",
            "utils.api.mys.base_request.BaseMysApi.endpoint_request",
            "utils.api.mys.account_request.AccountMysApi.get_stoken_by_login_ticket",
            "utils.api.mys.account_request.AccountMysApi.get_cookie_token_by_stoken",
            "utils.api.mys.account_request.AccountMysApi.get_all_token_by_stoken_os",
            "utils.cookie_manager.add_ck.get_ck_by_stoken",
            "utils.cookie_manager.add_ck.refresh_ck_by_uid_list",
            "buildin_plugins.core_command.user_login.send_add_ck_msg",
            "buildin_plugins.core_command.user_login.send_refresh_ck_msg",
        ],
        "tests/contracts/mys/mys_domestic_enrollment_contract.py": [
            "utils.database.models.GsUID.get_main_uid",
            "utils.api.mys.request.MysApi.get_daily_data",
            "utils.api.mys.base_request.BaseMysApi.get_stoken",
            "utils.api.mys.base_request.BaseMysApi.endpoint_request",
            "utils.api.mys.account_request.AccountMysApi.get_stoken_by_login_ticket",
            "utils.api.mys.base_request.BaseMysApi.get_user_fp",
            "utils.api.mys.account_request.AccountMysApi.get_cookie_token_by_stoken",
            "utils.api.mys.account_request.AccountMysApi.get_cookie_token_by_stoken_cn",
            "buildin_plugins.core_command.user_login.send_add_ck_msg",
            "utils.api.mys.request.MysApi.get_widget_resin_data",
            "utils.api.mys.tools.get_web_ds_token",
            "utils.api.mys.base_request.BaseMysApi.ck_in_new_device",
            "utils.api.mys.base_request.BaseMysApi._mys_request",
            "utils.api.mys.tools.get_ds_token",
            "utils.cookie_manager.add_ck.get_ck_by_stoken",
            "utils.cookie_manager.add_ck.refresh_ck_by_uid_list",
            "buildin_plugins.core_command.user_login.send_refresh_ck_msg",
        ],
        "tests/contracts/media/image_io_contract.py": [
            "utils.image.image_io." + name for name in (
                "sniff_image_mime", "guess_image_mime_from_name", "unwrap_image_url",
                "encode_pil_image", "decode_data_or_base64_uri", "bytes_from_inline_image_ref",
            )
        ],
    }
    index = defaultdict(list)
    for script, names in probes.items():
        for symbol in dict.fromkeys(names):
            index["gsuid_core." + symbol].append(script)
    return dict(index)
