"""Index the pinned native Python surface and its static consumers without importing it."""

import argparse
import ast
import hashlib
import json
import zipfile
import warnings
from collections import defaultdict
from pathlib import Path

from mys_schema_assets import model_samples

REFERENCE = "96cd7353be3100ff982bccc33e554961837c778e"
SOURCE_INDEX = "c538fa380d3b5ed12afc013be0e6218d1f75e47eb33d19c3fab87b229b487ff0"
ROOT = Path(__file__).resolve().parents[1]


def parse(path):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        return ast.parse(path.read_bytes(), filename=path.name)


def files(root, *, current=False):
    from current_reference import COMMIT, SOURCE_INDEX as CURRENT_INDEX

    reference, expected = (COMMIT, CURRENT_INDEX) if current else (REFERENCE, SOURCE_INDEX)
    entries = []
    for path in sorted((root / "gsuid_core").rglob("*.py")):
        if "plugins" in path.relative_to(root).parts[:2]:
            continue  # Native test runners may stage a plugin here.
        data = path.read_bytes().replace(b"\r\n", b"\n")
        sha = hashlib.sha1(
            b"blob " + str(len(data)).encode() + b"\0" + data
        ).hexdigest()
        entries.append((path.relative_to(root).as_posix(), sha))
    payload = "".join(f"{path} {sha}\n" for path, sha in sorted(entries))
    if hashlib.sha256(payload.encode()).hexdigest() != expected:
        raise ValueError(
            f"GsCore sources differ from {reference} ({len(entries)} files)"
        )
    return [root / name for name, _ in sorted(entries)]


def consumers():
    result = defaultdict(set)
    locks = json.loads((ROOT / "profiles/lock.json").read_bytes())
    for key, lock in locks.items():
        digest = lock["snapshot_sha256"]
        archive = ROOT / ".sayu-local" / "runtime" / f"{lock['package']}-{digest}.zip"
        with archive.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"{key} differs from its pinned archive")
            stream.seek(0)
            with zipfile.ZipFile(stream) as zipped:
                for name in zipped.namelist():
                    if not name.endswith(".py"):
                        continue
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", SyntaxWarning)
                        tree = ast.parse(zipped.read(name), filename=name)
                    for node in ast.walk(tree):
                        if isinstance(node, ast.ImportFrom) and (
                            node.module or ""
                        ).startswith("gsuid_core"):
                            for item in node.names:
                                result[f"{node.module}.{item.name}"].add(key)
                        if isinstance(node, ast.Import):
                            for item in node.names:
                                if item.name.startswith("gsuid_core"):
                                    result[item.name].add(key)
    return result


def symbols(body, prefix="", referenced=frozenset()):
    def exposed(name):
        return not name.startswith("_") or prefix + name in referenced

    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if exposed(node.name) or (
                prefix and node.name.startswith("__") and node.name.endswith("__")
            ):
                name = prefix + node.name
                kind = type(node).__name__
                if any(
                    ast.unparse(decorator) in {"overload", "typing.overload", "typing_extensions.overload"}
                    for decorator in node.decorator_list
                ):
                    kind = "overload"
                yield name, node, kind
                if isinstance(node, ast.ClassDef):
                    yield from symbols(node.body, name + ".", referenced)
        elif isinstance(node, (ast.AnnAssign, ast.Assign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and exposed(target.id):
                    yield prefix + target.id, node, "attribute"
        elif isinstance(node, (ast.Import, ast.ImportFrom)) and not prefix:
            for item in node.names:
                name = item.asname or item.name.split(".", 1)[0]
                if exposed(name):
                    yield name, node, "import"
        elif isinstance(node, ast.TypeAlias) and exposed(node.name.id):
            yield prefix + node.name.id, node, "type_alias"
        elif isinstance(node, (ast.If, ast.Try, ast.TryStar)):
            yield from symbols(node.body, prefix, referenced)
            yield from symbols(node.orelse, prefix, referenced)
            if isinstance(node, (ast.Try, ast.TryStar)):
                for handler in node.handlers:
                    yield from symbols(handler.body, prefix, referenced)
                yield from symbols(node.finalbody, prefix, referenced)


def explicit_exports(tree):
    """Read top-level literal __all__ declarations from the locked reference."""
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
                names = ast.literal_eval(node.value)
                if not isinstance(names, (list, tuple)) or not all(isinstance(n, str) for n in names):
                    raise ValueError("unexpected __all__ in pinned plugin API inventory")
                return frozenset(names)
    return None


def probes_by_symbol():
    # An entry names the probe that exercises part of a symbol's surface.
    # It never promotes untested arguments or inherited APIs to verified status.
    probes = {
        "trigger_contract": [
            "trigger.Trigger.check_command",
            "trigger.Trigger.get_command",
            "trigger.Trigger.gap_positions",
            "trigger.dispatch_sort_key",
        ],
        "layout_contract": [
            "server.GsServer.load_dir_plugins",
            "server.read_meta_plugin_info",
            "meta_plugins.require",
            "meta_plugins.provides_of",
            "meta_plugins.import_api",
            "meta_plugins.bind_meta_plugin_facade",
            "meta_plugins.unregister_meta_plugin",
            "meta_plugins.list_meta_plugins",
        ],
        "message_contract": [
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
        "sqlite_transaction_contract": [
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
        "table_management_contract": [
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
        "stored_user_contract": [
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
        "orm_contract": [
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
        "image_tools_contract": [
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
        "mys_account_contract": [
            "utils.api.mys.base_request.BaseMysApi.endpoint_request",
            "utils.api.mys.base_request.BaseMysApi.get_server_id",
            *("utils.api.mys.base_request.BaseMysApi." + method for method in (
                "check_os", "get_device_id", "get_seed", "generate_random_fp",
                "generate_seed", "generate_ID", "generate_model_name",
            )),
            "utils.api.mys.api.ApiEndpoint.get",
        ],
        "player_delivery_contract": [
            "utils.api.mys.request.MysApi.get_mihoyo_bbs_info",
            "utils.api.mys.request.MysApi.get_daily_data",
        ],
        "mys_read_error_contract": [
            "utils.api.mys.base_request.BaseMysApi._mys_request",
            "utils.api.mys.base_request.BaseMysApi._mys_req_get",
        ],
        "account_refresh_contract": [
            "utils.cookie_manager.add_ck.get_ck_by_all_stoken",
            "buildin_plugins.core_command.user_login.send_refresh_all_ck_msg",
            "utils.cookie_manager.add_ck.get_ck_by_stoken",
            "utils.cookie_manager.add_ck.refresh_ck_by_uid_list",
            "buildin_plugins.core_command.user_login.send_refresh_ck_msg",
        ],
        "upstream_account_contract": [
            "utils.image.image_tools.get_v4_footer",
            "utils.image.image_tools.add_footer",
            "buildin_plugins.core_command.core_user.send_bind_card",
            *("buildin_plugins.core_command.core_user.draw_user_card." + name
              for name in ("get_user_card", "get_keys", "get_class_name", "get_status_bool")),
            "status.plugin_status.register_status",
            "status.plugin_status.plugins_status",
            "buildin_plugins.core_command.user_login.send_add_ck_msg",
        ],
        "cache_contract": [
            "utils.database.models.GsCache",
            "utils.database.base_models.User.get_random_cookie",
            *(
                "utils.database.base_models.Cache." + name
                for name in (
                    "select_cache_cookie", "insert_cache_data", "refresh_cache",
                )
            ),
        ],
        "account_enumeration_contract": [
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
        "mys_cache_contract": ["utils.cache.gs_cache"],
        "hakush_contract": [
            "utils.api.hakush.models",
            *("utils.api.hakush.request." + name for name in (
                "get_hakush_char_list", "get_hakush_weapon_list",
                "get_hakush_char_data", "get_hakush_weapon_data",
            )),
        ],
        "mys_models_contract": [
            *model_samples(),
            "utils.api.mys.models", "utils.api.mys.api",
            "utils.api.mys.api.ApiEndpoint.__str__", "utils.api.mys.api.ApiEndpoint.has_cn",
            "utils.api.mys.api.ApiEndpoint.has_os",
            *(
                "utils.api.mys.api." + name.id
                for stmt in parse(ROOT / "worker/plugin_mys_schema/api.py").body
                if isinstance(stmt, ast.Assign)
                for name in stmt.targets if isinstance(name, ast.Name) and name.id.isupper()
            ),
        ],
        "mys_request_types_contract": [
            "utils.api.mys.base_request.GsUID", "utils.api.mys.base_request.GsUser",
            *("utils.api.mys.request.MysApi." + name for name in (
                "get_poetry_abyss_data", "get_season_post_data", "get_character",
                "get_character_list", "_normalize_character_list", "get_batch_compute_info",
            )),
            *(
                "utils.api.mys." + module + "." + (item.asname or item.name)
                for module in ("base_request", "account_request", "bbs_request", "sign_request", "request")
                for node in parse(ROOT / "worker/plugin_mys_schema" / (module + ".py")).body
                if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module in ("api", "models")
                for item in node.names
            ),
        ],
        "subscribe_contract": [
            "utils.database.models.Subscribe.ensure_owner",
            "utils.database.models.Subscribe.send",
            "subscribe.GsCoreSubscribe",
            *("subscribe.GsCoreSubscribe." + name for name in (
                "add_subscribe", "get_subscribe", "delete_subscribe", "update_subscribe_message",
                "update_subscribe_data", "muti_task", "_to_dict",
            )),
        ],
        "help_contract": [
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
        "scheduler_contract": [
            "aps.get_all_aps_job",
            "aps.remove_repeat_job",
            "aps.add_scheduled_job",
            "aps.start_scheduler",
            "aps.shutdown_scheduler",
        ],
        "ai_contract": [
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
        "app_life_contract": [
            "app_life",
            "utils.cookie_manager.qrlogin.get_qrcode_base64",
        ],
        "shutdown_event_contract": ["shutdown.shutdown_event", "app_life.lifespan"],
        "sign_contract": ["utils.sign.sign.sign_in"],
        "player_json_contract": [
            "utils.api.mys.request.MysApi." + name for name in (
                "get_character_detail", "get_character_list", "get_character", "get_calendar_data",
                "get_achievement_info", "get_season_post_data", "get_calculate_info",
                "get_batch_compute_info",
            )
        ],
        "mys_initial_fingerprint_contract": [
            "utils.api.mys.base_request.BaseMysApi.get_user_fp",
            "utils.api.mys.account_request.AccountMysApi.get_authkey_by_cookie",
        ],
        "mys_device_binding_contract": [
            "buildin_plugins.core_command.user_login.send_add_device_msg",
            "utils.cookie_manager.add_fp.deal_fp",
            "utils.database.base_models.BaseIDModel.full_insert_data",
            "utils.database.base_models.BaseIDModel.select_rows",
            "utils.api.mys.base_request.BaseMysApi.device_login_and_save",
            "utils.database.base_models.BaseModel.select_data_list",
            "utils.database.base_models.BaseIDModel.update_data_by_data",
            "utils.database.base_models.User.get_user_all_data_by_user_id",
        ],
        "mys_device_contract": [
            "utils.api.mys.base_request.BaseMysApi.device_login_and_save",
        ],
        "mys_history_contract": [
            "utils.api.mys.account_request.AccountMysApi.get_authkey_by_cookie",
            "utils.api.mys.request.MysApi.get_gacha_log_by_authkey",
            "utils.api.mys.base_request.BaseMysApi.get_stoken",
        ],
        "mys_role_cookie_contract": [
            "utils.api.mys.account_request.AccountMysApi.get_hk4e_token",
            "utils.api.mys.bbs_request.BBSMysApi.get_regtime_data",
            "utils.api.mys.bbs_request.BBSMysApi.get_draw_calendar",
            "utils.api.mys.request.MysApi.get_bs_index",
            "utils.api.mys.base_request.BaseMysApi.get_ck",
            "utils.api.mys.base_request.BaseMysApi.simple_mys_req",
            "utils.api.mys.base_request.BaseMysApi._mys_request",
        ],
        "mys_fixed_get_contract": [
            "utils.api.mys.request.MysApi.get_hard_challenge_data",
            "utils.api.mys.base_request.BaseMysApi.endpoint_request",
            "utils.api.mys.base_request.BaseMysApi._mys_request",
            "utils.api.mys.base_request.BaseMysApi.get_ck",
        ],
        "mys_activity_contract": [
            "utils.api.mys.sign_request.SignMysApi.get_sign_info",
            "utils.api.mys.sign_request.SignMysApi.get_sign_list",
            "utils.api.mys.base_request.BaseMysApi._mys_request",
            "utils.api.mys.base_request.BaseMysApi.get_ck",
        ],
        "mys_ledger_contract": [
            "utils.api.mys.sign_request.SignMysApi.get_award",
            "utils.api.mys.base_request.BaseMysApi._mys_request",
            "utils.api.mys.base_request.BaseMysApi.get_ck",
        ],
        "mys_game_session_contract": [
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
        "mys_game_cookie_contract": [
            "utils.api.mys.account_request.AccountMysApi.get_cookie_token",
            "utils.api.mys.account_request.AccountMysApi.get_cookie_token_by_game_token",
        ],
        "starrail_profile_contract": [
            *("utils.api.mys.base_request.BaseMysApi." + method for method in (
                "_mys_request", "simple_mys_req", "endpoint_request", "get_ck",
                "get_user_device_id", "get_user_fp",
            )),
            "utils.image.image_tools.get_event_avatar",
            "utils.image.convert.convert_img",
        ],
        "starrail_roster_contract": [
            "utils.api.mys.api.ApiEndpoint.get",
            *("utils.api.mys.base_request.BaseMysApi." + method for method in (
                "_mys_request", "simple_mys_req", "endpoint_request", "get_ck",
                "get_user_device_id", "get_user_fp",
            )),
            "utils.image.image_tools.get_event_avatar",
            "utils.image.image_tools.draw_pic_with_ring",
            "utils.image.convert.convert_img",
        ],
        "mys_daily_card_contract": [
            "utils.database.models.GsUID.get_main_uid",
            "utils.api.mys.base_request.BaseMysApi.endpoint_request",
            "utils.api.mys.request.MysApi.get_daily_data",
            "utils.api.mys.sign_request.SignMysApi.get_sign_info",
            "utils.api.mys.base_request.BaseMysApi.get_user_device_id",
            "utils.api.mys.base_request.BaseMysApi.get_user_fp",
            "utils.image.image_tools.CustomizeImage.get_image",
            "utils.image.convert.convert_img",
        ],
        "genshin_compute_contract": [
            "utils.api.mys.request.MysApi.get_batch_compute_info",
            "utils.api.mys.base_request.BaseMysApi.endpoint_request",
        ],
        "genshin_role_records_contract": [
            "utils.api.mys.base_request.BaseMysApi.simple_mys_req",
            "utils.api.mys.base_request.BaseMysApi.endpoint_request",
            "utils.api.mys.request.MysApi.get_info",
            "utils.api.mys.request.MysApi.get_gcg_info",
            "utils.api.mys.request.MysApi.get_gcg_deck",
        ],
        "mys_cn_note_contract": [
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
        "mys_bbs_contract": [
            "utils.api.mys.bbs_request.BBSMysApi.get_bbs_post_detail",
            "utils.api.mys.bbs_request.BBSMysApi.get_bbs_collection",
        ],
        "pool_contract": [
            "pool.to_thread",
            "pool.run_in_thread_pool",
            "pool.shutdown_pools",
        ],
        "inbound_adapter_contract": [
            "handler.handle_event",
            "handler.decode_inbound_frame",
        ],
        "bot_identity_contract": [
            "models.MessageReceive.bot_self_id",
            "models.Event.WS_BOT_ID",
            "models.Event.real_bot_id",
            "models.Event.__hash__",
            "models.Event.__eq__",
        ],
        "cache_maintenance_contract": [
            "utils.database.base_models.Cache.delete_error_cache",
            "utils.database.base_models.Cache.delete_all_cache",
        ],
        "core_directory_contract": [
            "utils.database.models.CoreUser." + name
            for name in (
                "get_all_user", "get_all_user_list", "get_distinct_user_count",
                "get_group_all_user", "get_group_all_user_count", "clean_repeat_user",
                "insert_user", "get_user_lang", "set_user_lang", "get_names_by_ids",
                "get_group_ids_for_user",
            )
        ],
        "user_language_contract": [
            "bot.call_bot",
            "bot.Bot.get_lang",
            "bot.Bot.t",
            "utils.database.models.CoreUser.get_user_lang",
            "utils.database.models.CoreUser.set_user_lang",
            "utils.database.models.CoreUser.insert_user",
            "utils.database.models.CoreUser.get_group_ids_for_user",
            "utils.database.models.CoreUser.get_names_by_ids",
        ],
        "minigg_contract": ["utils.api.minigg.request.minigg_request"],
        "minigg_catalog_contract": [
            "utils.api.minigg.request." + name
            for name in (
                "get_weapon_info", "get_weapon_costs", "get_weapon_stats",
                "get_character_info", "get_character_costs", "get_character_stats",
                "get_talent_info", "get_constellation_info", "get_others_info",
            )
        ],
        "waves_owner_preference_contract": ["bot.Bot.send_option"],
        "core_config_log_contract": ["config.core_config", "logger.logger"],
        "data_path_contract": ["data_store.get_res_path"],
        "native_contract": [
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
        "service_contract": [
            "sv.SV.set",
            "sv.Plugins.set",
            "sv.SV.enable",
            "sv.SV.disable",
        ],
        "sv_routing_contract": [
            "sv.get_plugin_available_prefix",
            "sv.get_plugin_prefixs",
            "trigger.registry_version",
        ],
        "waves_account_lookup_contract": ["utils.database.startup.trans_adapter"],
        "waves_binding_cleanup_contract": ["utils.database.base_models.Bind.delete_uid"],
        "binding_upsert_contract": ["utils.database.base_models.BaseIDModel.batch_insert_data_with_update"],
        "binding_contract": [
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
        "push_model_contract": [
            "utils.database.base_models.Push",
            "utils.database.base_models.Push.select_data_by_uid",
            "utils.database.config_switch.set_database_value",
        ],
        "config_contract": [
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
        "config_manager_contract": [
            "utils.plugins_config.gs_config.ConfigSetManager." + method
            for method in (
                "get_config", "get_all_configs", "list_available", "exists",
                "copy", "delete", "create_default", "drop_cache", "clear_cache",
            )
        ],
        "profile_store_contract": [
            "config.PluginConfigStore." + method
            for method in ("get", "get_all", "set", "mark_dirty", "save", "save_dirty", "save_all")
        ],
        "target_contract": [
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
        "adapter_log_contract": [
            "bot.Bot.logger",
            *["gs_logger.GsLogger." + name for name in (
                "__init__", "get_msg_send", "_send", "info", "warning", "error", "success"
            )],
        ],
        "package_discovery_contract": [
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
        "gss_contract": [
            "server.GsServer.on_bot_connect",
            "server.GsServer.send",
            "server.GsServer.broadcast",
        ],
        "startup_order_contract": ["server.on_core_start_before", "server.core_start_before_execute"],
        "binding_snapshot_contract": ["utils.database.base_models.Bind.get_uid_by_game"],
        "mys_role_card_loader_contract": [
            "utils.api.mys_api._MysApi", "utils.api.mys_api.gsconfig",
            "utils.api.mys.base_request.BaseMysApi.simple_mys_req_by_region",
            "utils.api.mys.base_request.BaseMysApi.simple_mys_req",
        ],
        "mys_live_exchange_contract": [
            "utils.api.mys.account_request.AccountMysApi.get_cookie_token_by_stoken",
            "utils.api.mys.account_request.AccountMysApi.get_stoken_by_login_ticket",
            "utils.api.mys.tools.generate_os_ds",
        ],
        "mys_exchange_arguments_contract": [
            "utils.api.mys.account_request.AccountMysApi.get_cookie_token_by_stoken",
            "utils.api.mys.account_request.AccountMysApi.get_cookie_token_by_stoken_cn",
            "utils.api.mys.account_request.AccountMysApi.get_all_token_by_stoken_os",
            "utils.api.mys.account_request.AccountMysApi.get_stoken_by_login_ticket",
        ],
        "mys_multi_exchange_contract": [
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
        "mys_domestic_enrollment_contract": [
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
        "image_io_contract": [
            "utils.image.image_io." + name for name in (
                "sniff_image_mime", "guess_image_mime_from_name", "unwrap_image_url",
                "encode_pil_image", "decode_data_or_base64_uri", "bytes_from_inline_image_ref",
            )
        ],
    }
    index = defaultdict(list)
    for script, names in probes.items():
        for symbol in dict.fromkeys(names):
            index["gsuid_core." + symbol].append("scripts/" + script + ".py")
    return dict(index)


def _adapter_and_storage_probes():
    """Link operations to the classes that define them in the current source tree."""
    identity = "scripts/bot_identity_contract.py"
    adapter_log = "scripts/adapter_log_contract.py"
    routing = "scripts/sv_routing_contract.py"
    orm = "scripts/orm_contract.py"
    cache = "scripts/cache_contract.py"
    providers = "scripts/public_api_contract.py"
    directory = "scripts/core_directory_contract.py"
    language = "scripts/user_language_contract.py"
    requests = "scripts/mys_request_types_contract.py"
    user_methods = "insert_user get_user_lang set_user_lang get_names_by_ids get_group_ids_for_user"
    return (
        ("models.Event", identity, "WS_BOT_ID real_bot_id __eq__ __hash__"),
        ("models.MessageReceive", identity, "bot_self_id group_id"),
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
        ("utils.database.base_models.Bind", "scripts/binding_snapshot_contract.py", "get_uid_by_game"),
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


def current_probes(*, request_imports=None):
    """Do not transfer behavior evidence across native revisions."""
    from ai_local_checks import probes as ai_local_probes
    from backup_archive_cases import PROBES as archive_probes
    from trace_metadata_contract import PROBES as trace_probes

    registry = "scripts/package_discovery_contract.py"
    card = "scripts/upstream_account_contract.py"
    enrollment = "scripts/mys_domestic_enrollment_contract.py"
    database = "scripts/database_bind_contract.py"
    tables = "scripts/table_management_contract.py"
    traffic = "scripts/traffic_contract.py"
    archive = "scripts/history_cache_contract.py"
    resources = "scripts/resource_download_contract.py"
    target = "scripts/target_contract.py"
    reply = "scripts/command_reply_contract.py"
    local = "scripts/plugin_local_contract.py"
    drawing = "scripts/image_tools_contract.py"
    stored = "scripts/stored_user_contract.py"
    push = "scripts/push_model_contract.py"
    subscription = "scripts/subscribe_contract.py"
    lifecycle = "scripts/worker_restart_contract.py"
    surface = "scripts/plugin_surface_contract.py"
    settings = "scripts/config_contract.py"
    storage = "scripts/config_manager_contract.py"
    ai = "scripts/ai_contract.py"
    web = "scripts/app_life_contract.py"
    sign = "scripts/sign_contract.py"
    help_api = "scripts/help_contract.py"
    groups = (
        *archive_probes,
        *ai_local_probes(ai),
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
        ("segment", "scripts/message_contract.py", "pic_srv SERVER pclient IS_UPLOAD URL_MAP"),
        ("utils.sign.sign", sign, "sign_in sign_error single_daily_sign daily_sign"),
        ("utils.api.mys.sign_request.SignMysApi", sign, "get_sign_info get_sign_list mys_sign"),
        ("sv.SV", "scripts/service_contract.py", "set enable disable"),
        ("sv.Plugins", "scripts/service_contract.py", "set"),
        ("global_val", "scripts/message_contract.py", "merge_dict get_global_val get_platform_val"),
        ("models", "scripts/message_contract.py", (
            "Event Message MessageReceive MessageSend NODE_MAX_MEDIA format_node_preview normalize_node_items "
            "TraceContext HttpTraceContext TaskContext HttpTraceLife HttpTraceListItem HttpTraceLogLine "
            "HttpTraceDetail HttpTraceJsonlRecord"
        )),
        ("handler", "scripts/inbound_adapter_contract.py", "decode_inbound_frame msg_process"),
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
        ("config.CoreConfig", "scripts/core_config_log_contract.py",
         "get_config set_config lazy_set_config lazy_write_config update_config write_config"),
        ("logger", "scripts/core_config_log_contract.py", (
            "LOG_PATH error_mark_path LOG_MODULE_EMOJI "
            "LogRecord LogEntry LEVEL_NUM_MAP IS_DEBUG_LOG format_callsite_processor reduce_message "
            "reduce_event_dict format_event_for_console colorize_brackets_processor highlight_plugin_processor "
            "add_plugin_origin_processor ensure_event_emoji_processor "
            "logger TraceCapableLogger TraceCapableBoundLogger handle_exceptions hl_plugin "
            "strip_plugin_marks resolve_plugin_from_pathname format_origin_badge format_plugin_name_badge emoji_for_origin"
        )),
        ("i18n", "scripts/core_config_log_contract.py", "LOG_MODULE_EMOJI"),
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
        ("config.PluginConfigStore", "scripts/profile_store_contract.py",
         "get_all get set mark_dirty save save_dirty save_all"),
        ("message_history.manager", surface, "register_node_media node_items_to_history"),
        ("message_history.cache", archive, (
            "cache_hours cache_enabled bind_loop payload_from_record enqueue purge_expired "
            "query_messages query_session_stats fetch_latest_rows cache_size CoreMessageCache "
            "CoreMessageCache.batch_insert CoreMessageCache.select_recent CoreMessageCache.select_expired_sessions "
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
        ("ai_core.configs.models", ai, (
            "parse_provider_config_name format_provider_config_name normalize_provider_config_name "
            "to_thinking_level to_request_method normalize_gemini_base_url provider_config_exists "
            "get_task_model_overrides save_task_model_overrides save_task_model_graph get_task_model_graph "
            "sync_saved_graph_slot list_active_provider_config_refs resolve_task_route get_config_name_for_task "
            "get_2nd_config_name_for_task get_max_concurrency_for_config get_model_config_by_full_name "
            "get_model_config_for_task get_model_fingerprint_for_task get_provider_for_task"
        )),
        ("utils.backup.backup_files", "scripts/backup_files_contract.py", "backup_file clear_path_all_file clean_log"),
        ("utils.backup.backup_core", "scripts/backup_files_contract.py", "remove_old_backups"),
        ("utils.backup.zip_manifest", "scripts/backup_files_contract.py", (
            "BACKUP_MANIFEST_NAME MANIFEST_FORMAT MANIFEST_FORMAT_VERSION parse_manifest"
        )),
        ("utils.backup.restore", "scripts/backup_files_contract.py", (
            "validate_entry_name init_upload upload_session append_upload_chunk complete_upload"
        )),
        ("utils.backup.dir_stats", "scripts/backup_files_contract.py", (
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
        ("server.GsServer", "scripts/gss_contract.py", "on_bot_connect send broadcast"),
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
        ("utils.cookie_manager.add_ck", "scripts/account_refresh_contract.py",
         "get_ck_by_all_stoken get_ck_by_stoken refresh_ck_by_uid_list"),
        ("buildin_plugins.core_command.user_login", "scripts/account_refresh_contract.py",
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
        ("trigger", "scripts/trigger_contract.py", (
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
            "get_mutiply_map set_event set_mutiply_event wait_for_key"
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
        ("startup_info", "scripts/startup_order_contract.py", "CoreStartupInfo core_startup_info"),
        ("server", "scripts/startup_order_contract.py", "on_core_start_before core_start_before_execute"),
        ("app_life", web, "app"),
        ("aps", "scripts/scheduler_contract.py", (
            "Job scheduler job_defaults misfire_grace_time start_scheduler shutdown_scheduler "
            "get_all_aps_job add_scheduled_job remove_repeat_job _get_trigger_description"
        )),
        ("aps", "scripts/scheduler_timing_contract.py", "scheduler shutdown_scheduler"),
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
        ("utils.cache", "scripts/mys_cache_contract.py", "gs_cache CACHE IMAGE_CACHE"),
        ("utils.api.minigg.request", "scripts/minigg_contract.py", (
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
        ("utils.api.mys.account_request.AccountMysApi", "scripts/mys_game_session_contract.py",
         "get_stoken_by_game_token get_cookie_token_by_stoken"),
        ("utils.api.mys.account_request.AccountMysApi", "scripts/mys_game_cookie_contract.py",
         "get_cookie_token get_cookie_token_by_game_token"),
        ("utils.api.mys.request.MysApi", "scripts/mys_game_session_contract.py", "get_mihoyo_bbs_info"),
        ("utils.api.mys.account_request.AccountMysApi", "scripts/mys_passport_contract.py",
         "get_cookie_token_by_stoken_cn exchange_hyp_stoken_to_bbs_stoken _parse_stoken_fields"),
        ("utils.api.mys.base_request.BaseMysApi", "scripts/mys_device_contract.py",
         "device_login_and_save"),
        ("utils.cookie_manager.add_fp", "scripts/mys_device_binding_contract.py", "deal_fp"),
        ("buildin_plugins.core_command.user_login", "scripts/mys_device_binding_contract.py",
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
    )
    probes = {}
    if request_imports is not None:
        # Alias identity is exercised by the paired probe for exactly these
        # imports. No claim is made here about invocation of the endpoints.
        for module, aliases in request_imports.items():
            for alias in aliases:
                key = f"gsuid_core.utils.api.mys.{module}.{alias}"
                probes[key] = ["scripts/mys_request_types_contract.py"]
    for module, path, names in groups:
        for name in names.split():
            paths = probes.setdefault(f"gsuid_core.{module}.{name}", [])
            if path not in paths:
                paths.append(path)
    return probes


def proof_index():
    """Keep the single-probe lookup used by existing inventory consumers."""
    return {name: paths[-1] for name, paths in probes_by_symbol().items()}


# These are the observed limits of each probe, not blanket claims about a module.
PROBE_LIMITS = {
    "public_api": (
        "Checks URL, response decoding, error behavior and local cache reuse with HTTPX transports. "
        "No live provider traffic or host delivery."
    ),
    "trace_metadata": (
        "Manual trace and HTTP collector lifecycle, anonymous metadata, private archive "
        "queries and counts. No automatic capture of host requests or plugin messages."
    ),
    "plugin_local": (
        "Local defaults, IP parsing, isolated counters and static Ambr tables. "
        "No host authentication, proxy configuration or remote API."
    ),
    "history_cache": (
        "Opt-in private non-account deliveries. Raw segments, queue writes, pagination, "
        "session summaries, explicit expiration, disabled retention and reopen. No shared console history."
    ),
    "traffic": (
        "Startup UUID cleanup and a plugin-local WebUser table inside a separate lifecycle database. "
        "No host sign-in, administrator or role grants. "
        "Private command summaries, deltas, rollover, aggregates and traffic across restart. "
        "No host-wide dashboard or autonomous collection."
    ),
    "backup_files": (
        "Private resource copies, same-day replacement, exact date expiry and glob cleanup. "
        "Manifest parsing, entry-name validation and cached plugin directory statistics. "
        "ZIP, preview, skip and overwrite with rollback copies require active management "
        "authority for the plugin's resources. Includes private chunked ZIP uploads and expiry, "
        "excluding host storage and live database replacement."
    ),
    "command_reply": (
        "Native and typed command adapters with a known absence of recall IDs. "
        "Group and direct replies, original sender and quote, media and targeted "
        "delivery within the current route. No third-party sends or moderation."
    ),
    "plugin_surface": (
        "Local resource archives, color text, account type hierarchy, token projection and disabled verification. "
        "QR image and offline model message conversion. No master configured. "
        "No login transport or interactive verification. "
        "Message roles with empty host lists, inline media, memory references and eviction. "
        "Host-bound adapter events, HTTP direct replies, slot contention, meta events and dialogue history. "
        "No YGL raw receiver or arbitrary platform delivery. "
        "Pinned group media after eviction. Extra owner isolation is Loader-only. No remote image fetch. "
        "Service prefix keywords, forced identity refresh and command declaration. "
        "Agent hook filtering, capability checks, composition and slot replacement with AI disabled. "
        "Plugin admin page registration, removal and local model aliases without a WebConsole server. "
        "AI-off registration, manual records, check callbacks, entity binding and local embedding plugin. "
        "Mirror classification and non-Git snapshots only. Template markup and decoded image pixels, "
        "local fonts, CSS and Markdown. No Git writes, network rendering, model service or platform delivery."
    ),
    "worker_restart": (
        "0.12.5 supervised startup and scheduler requests only, without notification. "
        "Three isolated interpreters per side, matching shutdown order, rate guard and legacy model resolution. "
        "Trigger index, direct callbacks, default Bot stream hooks and adapter arguments. "
        "No restart of AstrBot, custom shell command or platform delivery."
    ),
    "resource_download": (
        "Offline public mirror, nested indexes, file changes, errors and JSON expiry. "
        "Loader reads declared static resources only and confines JSON caching to the plugin directory."
    ),
    "database_bind": (
        "GsCore 0.12.5 private SQLite binds. Registration, independent same-name tables, startup, "
        "hook order, per-statement migration recovery, late binds, backup selection, savepoints, "
        "queue priority, cancellation, SQL interruption, timeout rollback, explicit sessions, "
        "role and credential reads, schema reflection, qualified table CRUD and CSV across reopen. "
        "Public JSON cache reopen and Loader-only private cache isolation. "
        "Loader uses logical paths and private owner files. Only managed session factory contexts. "
        "No external DSN, unrestricted engine or backup export."
    ),
    "mys_passport": (
        "CN app session and Cookie exchange. Synthetic aliases, versions, incomplete returns, "
        "refusal, restart and isolation. Native HTTP vs a scoped provider operation. "
        "No live credentials, QR login or production provider."
    ),
    "table_management": (
        "Registered plugin tables in isolated SQLite with management authority. Covers metadata, "
        "filters, CRUD, CSV batches, merge, rollback, startup snapshots and legacy statistics. "
        "Excludes host databases, cross-owner restores and WebConsole access."
    ),
    "stored_user": "Synthetic GsUser rows, explicit and omitted adapters, missing fields, invalidation and two process generations. The Loader keeps adapter files separate when native omits the adapter filter.",
    "data_path": "Existing local files, directory creation, cwd-relative targets and reopen across two processes. Loader anchors returned paths to the profile and denies targets outside it.",
    "trigger": "Registered callbacks, ordering and match samples; adapter-specific triggers need a trusted event.",
    "layout": "Pinned ordinary and meta-plugin layouts; cross-profile imports require a host grant.",
    "message": "Compared wire models, segments and image encoding at two configured JPEG qualities, including async thread-pool shutdown. Delivery acknowledgments depend on the adapter.",
    "orm": "Compared private SQLite models and sessions. Ordered UID lists and role switching were exercised on the pinned WavesBind model, including legacy lists and empty selections. Owner data stays partitioned by actor and adapter.",
    "cache": "Compared built-in and plugin-defined User and Cache policies across reopen. --selection-only checks owner and role isolation, callback order and arguments, deferred writes, errors on either side of the first write savepoint, uniqueness failures and retained rows. Cache methods delegating through super are exercised. Custom SQL inside cache callbacks and writes from account query hooks remain unverified.",
    "cache_maintenance": "Compared GsCache maintenance across restart, transaction errors and cancellation. Native updates all owners; the Loader requires a private GsUser store.",
    "image_tools": "Fixed drawing inputs, pixels, variable font weights, wrapping and cached avatars via "
                   "controlled HTTP. Includes Pillow builds rejecting an isolated newline glyph. "
                   "Live URLs still require media authority.",
    "image_io": "Compared inline references, image types, encoder bytes, frames, cursor positions and errors. Remote and filesystem reads are outside this probe.",
    "mys_exchange_arguments": "Canonical and versioned full_sk, domestic and overseas single-reference results, domestic default ticket and authority errors. The full versioned header requires separate authority.",
    "mys_multi_exchange": (
        "Confirmed overseas sets with versioned cookie, login and session references. "
        "The v2 input probe binds the submitted account alias to the exchange. "
        "The mapped-role probe checks a secondary role and an independently authorized target. "
        "The refresh probe compares a refusal and replacement of all three stored fields after reopening. "
        "Compared cookie field order, role cards, owner isolation and queries after both processes reopened. "
        "After a lost receipt the Loader fences resubmission. Native may submit again. "
        "Domestic device enrollment has a separate probe."
    ),
    "mys_domestic_enrollment": (
        "Original private intake after a confirmed session exchange and role card. "
        "Compares account writes, image pixels, and reopened reads including queryless session GET. "
        "A separate plugin compares typed and direct session reads with a fixed game parameter. "
        "Mapped roles distinguish role reads from reads authorized for the session holder. "
        "The refresh probe uses the actor's stored session with separately granted exchanges. "
        "The v2 probe includes direct sessions and ticket results with an alias supplied on intake. "
        "Only an invocation-local proof intent is supported. Standalone proof strings are unavailable. "
        "Stored profiles cover retained or absent fingerprints, including initialization on "
        "a first session or role read and rejection of an in-flight profile replacement. "
        "Pre-cookie device setup and real device login are outside this probe."
    ),
    "mys_account": "Isolated credentials and controlled HTTP. No production login, signing issuer or service acceptance.",
    "player_delivery": "Original handlers with a private CoreRuntime grant, SQLite and a cooperating loopback issuer. The live scheduler host has no such player issuer. Standalone overseas Star Rail signing remains unavailable.",
    "mys_read_error": "Owner's read-only GET, connection refusal, malformed response, ordered messages, and no-Bot failure. Uncertain requests are not replayed.",
    "account_refresh": (
        "Owner refresh, missing and malformed credentials, stored rows and reopen. "
        "Bulk refresh covers empty and single-owner inventory only. Multi-owner writes are denied. "
        "The SDK issuer rejects the matching native request on first load and reopen. No live exchange."
    ),
    "account_enumeration": "Compared raw lists with a private administrator grant. Ordinary production chat cannot enumerate.",
    "upstream_account": "Original chat callbacks on synthetic inputs. --binding-card compares registered private cards, model fields, footer pixels and GsPush field errors. Shared-role reads retain owner isolation. --account-status also compares callback replacement, ordered badges and registered account counters on explicit read-only snapshots. No production administrator inventory.",
    "mys_cache": (
        "Sync and async cache hits, image conversion, expiration and exceptions in isolated processes. "
        "Loader entries belong to one active lease and retired generations are denied."
    ),
    "mys_models": "Compared pinned model definitions and public endpoint values and regions. A declaration does not authorize network access.",
    "player_json": "Overseas role JSON and dated GET plus mainland and overseas calculation reads. Compared nested records, ordered IDs and provider refusal. Foreign users and revoked grants made no resource calls on Loader. Synthetic data only.",
    "mys_game_session": "Shared plugin compares session profile, independent Cookie consent, role list, owner storage and reopen. Loopback issuer, no live login, mobile signature or device registration equivalence.",
    "mys_game_cookie": "Shared test plugin on both game workers. Two domestic game-token APIs, scalar cookie reference, refusal, owner and input-type separation. No live login or extended response fields.",
    "starrail_profile": "Star Rail mainland profile with three ordered reads on a single role grant. Controlled services, private RGB comparison, changed level on reopen and refusal on the final read.",
    "starrail_roster": "Original Star Rail handler with mainland and overseas signed reads, separate mainland detail grant, privacy refusal, missing overseas detail URL, isolated owner, reopen and private RGB comparison. Controlled services only.",
    "mys_daily_card": "Original overseas daily cards in Genshin and Star Rail. Checked joined role reads, refusal, isolated owner, reopen and exact RGB through the prepared event sender. Controlled services and test event only.",
    "genshin_compute": "Original inventory handler with independent card and calculation grants. Compared full batch fields, device, controlled refusal and unbound actor. Successful inventory rendering and live publisher access are unverified.",
    "mys_cn_note": "Mainland status with default and custom stored device profiles, original game handlers and public GET/JSON calls under bounded multi-path grants. The publisher and issuer are controlled. New device issuance and live sessions remain open.",
    "mys_initial_fingerprint": "No row, role without credentials and overseas pre-session lookup. Signed issuer performs one initialization per consent. No live registration, generated device value or signature comparison.",
    "mys_device_binding": "Native private handler with existing device attributes. Compare parsing, owner queries, shared Cookie across roles, storage, device receipt order, empty account and refusal. A second identical request reuses confirmed receipts. Conflicting sessions and concurrent role changes deny completion. No device generation or live login.",
    "mys_device": "Direct login/save with a stored private Cookie, confirmed session and exact device grant. Controlled acceptance, business refusal, malformed profile and restart. No device generation or live authentication.",
    "mys_history": "Role session metadata, committed reference and paged private GET on both territories. Controlled services. The worker never receives an exportable key. No real login or third-party link export.",
    "mys_role_cookie": "Secondary role cookie issued on both territories, domestic registration handler and two direct GET readers. Checked ordered fields, cookies, error handling and reopen. No live credentials, overseas registration query or collection action.",
    "mys_fixed_get": "Cold domestic and overseas GET JSON reads via the public API and original handler, with distinct proof profiles. Compared role fields, application, success and refusal. No live service, native cache lifetime or signature algorithm comparison.",
    "mys_activity": "Read-only status and rewards in both regions for Genshin and Star Rail. Checked missing credentials, request fields, refusal, malformed success, reopened storage and recovery. No reward claim or live service.",
    "mys_ledger": "Original monthly readers with repeated success, refusal and recovery. Checked regional role fields, device headers, private delivery, other actor and revoked grant. No live publisher, login or check-in.",
    "mys_request_types": "Checked identity of the public request-module imports against their canonical types and endpoints. A plugin used the mapped account classes and request alias in a controlled private game-record GET.",
    "hakush": "Compared all 25 TypedDict models and four public readers in each sealed profile against GsCore. Checked method, URL, user agent, dictionary and non-dictionary results, and malformed JSON. Host detail requests are limited to IDs in the pinned public catalog. Live provider availability and arbitrary private requests remain unverified.",
    "subscribe": "Compared private preferences, privileged owner provisioning and text/options via an isolated bound recipient. No scheduled delivery or live platform transport.",
    "help": "Compared account hints, default-prefix errors, texture files, required help fields, duplicate registration, owner cleanup, rendering, cached output and offline HTML inputs for BBS and HHW. Host projection and live downloads are separate.",
    "scheduler": "Compared job registration and management. See scheduler_timing_contract.py for misfires and retirement.",
    "scheduler_timing": (
        "Worker-local job ordering, callback arguments and results, coalescing, missed runs, "
        "cancellation and replacement. Running synchronous threads may finish after stop. "
        "No scheduled platform delivery."
    ),
    "ai": "Disabled registry, resource directory layout, and seeded string helper samples. Enabled providers and live model calls remain open.",
    "app_life": "In-process ASGI and QR form behavior. Public HTTP exposure and real accounts remain open.",
    "shutdown_event": "Same plugin completed background work at shutdown across two native lifespans and two worker generations.",
    "sign": "Stored owner sessions, expiry, single renewal, failure status, reopen, private and group summaries, and one-owner daily inventory. POST uses an isolated transport. No live account actions or challenge service.",
    "mys_bbs": "Controlled public post and collection responses. The Loader test injects a web proof issuer and omits native mobile headers. Production signing and endpoint acceptance remain open.",
    "genshin_role_records": "Original overseas Genshin and Star Rail handlers with synthetic enrollment, fixed role authorization and a loopback TLS publisher. Star Rail compares the application and device for index, challenge and rogue_tourn. Repeated Genshin index reads revalidate across calls. Domestic and custom devices remain open.",
    "pool": "Generation-owned thread executor. Isolated subprocess execution remains open.",
    "inbound_adapter": "Compared controlled adapter frames. Production YGL lacks trusted raw frames and role grants.",
    "bot_identity": "Compared event equality, receiving bot identity, mentions and session keys for adapter frames and command text. Command events have no websocket connection.",
    "core_directory": "Lifecycle database only. Compared native user rows, groups, counts, language, aggregation, cleanup errors and reopen. Private chat cannot enumerate the directory. No platform roster sync.",
    "user_language": "Compared bound-user language, group limits, nickname selection and translation lookup. Other users require another grant.",
    "push_model": "Compared SrPush, UID lookup, mutations and reopening. With --config-switch, maps field hints to actual model writes and checks ordinary/denied owners. No notification delivery.",
    "sqlite_transaction": "Compared first-savepoint durability, rollback, concurrent updates and reopening. Guarded account writes keep an outer transaction. Cross-owner visibility differs.",
    "minigg": "Compared controlled external responses and errors. Live availability depends on the publisher.",
    "minigg_catalog": "Compared finite public catalog queries and success bodies. Core can withhold provider error bodies.",
    "waves_owner_preference": "Compared text-only option replies, including hiding the button action for owned UID lists; rich adapters remain open.",
    "waves_account_lookup": "Compared two upstream account lookup methods on isolated synthetic owner rows before and after reopening, including duplicate and pre-migration rows.",
    "waves_binding_cleanup": "Compared the fixed plugin's call to Bind.delete_uid and its subsequent owner-scoped cleanup, including a repeated removal and a process restart. Record creation is reported separately.",
    "core_config_log": "Compared local configuration and logging. Host-wide configuration changes require host authorization.",
    "native": "Two generations of the same self-owned test plugin, as a directory or a pinned standalone file. Compared replies, service ownership and routing, lifecycle and persisted state. Unexercised event shapes remain open.",
    "service": "Compared local service gates and priority. Cross-profile management requires host authorization.",
    "sv_routing": "Compared prefix resolution, registration snapshots, registry versions and authorized route settings across two generations. Shared cross-plugin dispatch is native-only.",
    "binding": "Compared isolated UID lists, mutations, Cookie field selection, region precedence and local account-derived IDs. GsBind checks include insertion, group reads after reopen, and distinct mapped columns with an explicit profile inventory grant (--only-distinct). Other models and production inventory grants are outside the distinct comparison.",
    "binding_upsert": "Compared GsBind conflict targets, selected columns, chunk commits, cancellation and restart. Explicit IDs require an existing binding owned by the current user and adapter.",
    "config": "Profile-local settings and button callbacks, progress, failure and interruption. No WebConsole server.",
    "config_manager": "Compared profile-local config sets, file operations and cache identity. Shared host ACL is separate.",
    "profile_store": "Profile-local switches, priority, deferred writes, migration and registration. Mutable arguments are shared only within an authorized write scope. ACL fields remain restricted.",
    "target": "Controlled adapter, ordered text/file/image frames and invocation-scoped waiter registries. "
              "Same-route command replies on the worker result path. No live cross-actor grant.",
    "adapter_log": "Four native wire levels, connection replacement and native error behavior. The local adapter retains level counts only.",
    "package_discovery": (
        "Default branch selection, local dependency and manifest planning, cache and store fallback only. "
        "No remote manifests or installation. "
        "Discovery order, circular imports, retry, startup flags, provider binding and legacy settings. "
        "The meta probe checks package exports and symbol identity before registration, "
        "while a provider is active and after removal. No external service requests. "
        "The variant probe covers file and directory layouts, relative imports, cache "
        "identity and chat replies through mode changes in a single profile."
    ),
    "gss": "Compared sync and async connection callbacks, one-target send, a missing target and broadcast with two in-memory adapters. Disconnect retention differs. Live host adapter connections remain unverified.",
    "startup_order": "Compared the scheduler state in startup and shutdown hooks. The worker withholds ready until startup completes.",
    "binding_snapshot": "Compared committed UID reads while a second SQLite connection holds a write transaction, and after commit or rollback.",
    "mys_role_card_loader": "Compared account-level region requests and plugin subclass dispatch with a test identity and controlled service. Game-device authentication is a separate transport contract.",
    "mys_live_exchange": (
        "Overseas single-reference exchange through the public API and original chat handlers. "
        "Checks include issuer failures, rotation, saved-session reads and uncertain submissions. "
        "The native standalone proof is a string. The Loader requires a complete authorized request. "
        "The separate multi-field probe covers compound overseas results."
    ),
}


def contract_record(symbol, kind, node, probe):
    paths = [probe] if isinstance(probe, str) else (probe or [])
    if kind == "overload":
        paths = []
    probe = paths[-1] if paths else None
    record = {"symbol": symbol, "kind": kind, "behavior_probe": probe}
    record["behavior_samples"] = [
        {"probe": path, "scope_and_gap": PROBE_LIMITS[Path(path).stem.removesuffix("_contract")]}
        for path in paths
    ]
    definition = symbol
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        definition += "(" + ast.unparse(node.args) + ")"
        if node.returns is not None:
            definition += " -> " + ast.unparse(node.returns)
    elif isinstance(node, ast.ClassDef) and node.bases:
        definition += "(" + ", ".join(map(ast.unparse, node.bases)) + ")"
    elif isinstance(node, ast.AnnAssign):
        definition += ": " + ast.unparse(node.annotation)
    elif isinstance(node, (ast.Import, ast.ImportFrom, ast.TypeAlias)):
        definition = ast.unparse(node)
    record["native_declaration"] = definition
    if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        documentation = ast.get_docstring(node)
        if documentation:
            record["native_doc_summary"] = documentation.split("\n\n", 1)[0]
            record["docstring_has_usage_example"] = any(
                marker in documentation for marker in ("使用范例", "使用示例", "Example:", "Examples:", ">>> ")
            )
    if probe is None:
        record["loader_status"] = "unverified"
        record["gap"] = (
            "This overload has no input-specific comparison indexed."
            if kind == "overload" else "No symbol-level native comparison indexed."
        )
    else:
        record["loader_status"] = "sampled"
        record["scope_and_gap"] = record["behavior_samples"][-1]["scope_and_gap"]
    return record


CURRENT_LIMITS = {
    "scripts/mys_request_types_contract.py": (
        "Verifies identity for request-module imports from api and models. Exercises a plugin "
        "subclass with controlled records. Importing an endpoint does not authorize its use."
    ),
    "scripts/sv_routing_contract.py": (
        "Prefix and registry changes across reload. GsCore keeps the original SV owner after "
        "force=True. The Loader also honors revocation by the active package. The comparison "
        "records this stricter gate separately and checks both services after re-enabling."
    ),
    "scripts/help_contract.py": (
        "Current pin via --current. Default and custom icon pixels, resource bytes, label truncation, "
        "registration, cleanup, core and plugin help, cached output, chart axes, isolated database "
        "title counts and status components. No host telemetry or full status card. The core help "
        "renderer requires a registered core_command prefix. Loader assets stay inside the profile."
    ),
    "scripts/core_config_log_contract.py": (
        "Profile configuration, logger types, severity, binding, plugin labels and exception decoration. "
        "The worker retains only bounded severity and call-site information. Host denials propagate."
    ),
    "scripts/config_manager_contract.py": (
        "Private config sets, type aliases, directory layout and dated JSONL indexes, shards, "
        "legacy files, counts and retention. Worker cleanup requires management permission "
        "and rejects unrelated files. No host log access or frontend assets."
    ),
    "scripts/ai_contract.py": (
        "AI disabled. Profile-local provider settings, task registration, graph persistence, "
        "routing and configuration fingerprints. Plugin nodes, tool packs, local trigger replay, "
        "default prompt composition, scope keys, agent profiles, message filtering, "
        "reply plans, MCP parameter and tool conversion. No named host personas, "
        "model execution, memory ingestion, MCP transport or real delivery."
    ),
    "scripts/message_contract.py": (
        "Event and message fields, nested forward normalization, indexed previews and "
        "the configured image path. Cache access requires a declared static resource. No uploads."
    ),
    "scripts/app_life_contract.py": (
        "0.12.5 in-process ASGI alias, router and static requests, empty CORS list, QR bytes, "
        "status replacement and controlled image responses. No listener or live authentication."
    ),
    "scripts/subscribe_contract.py": (
        "0.12.5 private subscription operations, receiver selection, stale connection writeback and reopen. "
        "In-memory records, paging and events in a single owner partition. Broadcast requires "
        "pre-bound routes to one destination and surfaces delivery errors. Controlled adapter only. "
        "No global history, persistent history cache, AI inbox or live platform delivery."
    ),
    "scripts/mys_domestic_enrollment_contract.py": (
        "Private 0.12.5 handlers with synthetic ticket and v2 session inputs. "
        "Role list, Cookie storage, enrollment image, reopen, owner refresh and refusal. "
        "No real device, issuer or game credentials."
    ),
    "scripts/package_discovery_contract.py": (
        "--variant parent checks intermediate packages, import precedence and generation cleanup. "
        "--imports covers generation-local module caching, RSS attribution and name normalization. "
        "--meta covers local manifests, provider hooks, model resolution, legacy configuration and "
        "dependency plans with a supplied manifest fetcher and controlled external Git status. "
          "Git queries cover a non-Git directory, an absent entry and supplied commit and mirror records. "
          "Tool selection uses explicit configuration. No host process inspection, Git execution or reloading. "
          "Also checks Python requirement planning and an empty queue flush. The Loader refuses installations. "
        "Plugin page registration, file lookup and in-process ASGI routes include an unauthenticated 401. "
        "No host login, WebConsole listener, cross-profile loading or remote catalog."
    ),
    "scripts/push_model_contract.py": (
        "Private role settings only. --commands dispatches the same bind, switch, read and removal "
        "plugin across process generations. --builtin-only checks model identities and owner isolation. "
        "--config-switch uses the original Star Rail Push model. No scheduled delivery."
    ),
    "scripts/gss_contract.py": (
        "Memory adapters only. Connection callbacks, send and broadcast, retained connection "
        "identities, expiry, overlapping reconnect and shutdown. No host platform registration."
    ),
    "scripts/upstream_account_contract.py": (
        "Synthetic role writes, table readiness, card pixels, account counters and errors. "
        "Owner isolation differs for a shared role. --ordered-reply checks worker frames, "
        "including direct forward nodes. Transport headers depend on the HTTP client version. "
        "No external authentication or platform receipt."
    ),
}


def annotate_current(record):
    """Indexing a handler's behavior does not establish direct importability."""
    samples = record["behavior_samples"]
    for sample in samples:
        if sample["probe"] in CURRENT_LIMITS:
            sample["scope_and_gap"] = CURRENT_LIMITS[sample["probe"]]
    if not samples:
        return
    record["scope_and_gap"] = samples[-1]["scope_and_gap"]
    if record["symbol"] == "gsuid_core.utils.cookie_manager.add_ck._deal_ck":
        record["loader_status"] = "internal_only"
        record["gap"] = (
            "Invoked behind the private owner guard and output filter. "
            "The native raw credential-bearing summary is not a public worker export."
        )


def check_probe_targets(probes, declarations):
    missing = probes.keys() - declarations
    if missing:
        raise ValueError("No pinned implementation for " + ", ".join(sorted(missing)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("--current", action="store_true", help="Use the 0.12.5 pin and only its own probes")
    parser.add_argument(
        "--contracts", action="store_true",
        help="Emit a JSON line for each native declaration with its behavior and limits",
    )
    parser.add_argument(
        "--observe-loader", type=Path, metavar="PYTHON",
        help="With --contracts, inspect the same names from inside an isolated packaged worker",
    )
    parser.add_argument("--worker", type=Path, help="Derive the offline fixture from this sealed worker")
    parser.add_argument("--worker-sha256", help="Expected digest of the sealed worker")
    args = parser.parse_args()
    if args.observe_loader and not args.contracts:
        parser.error("--observe-loader requires --contracts")
    if bool(args.worker) != bool(args.worker_sha256) or (args.worker and not args.observe_loader):
        parser.error("--worker and --worker-sha256 must be used together with --observe-loader")
    from current_reference import COMMIT

    sources = files(args.reference, current=args.current)
    uses = consumers()
    if args.current:
        from mys_request_types_contract import declared_imports

        proofs = current_probes(request_imports=declared_imports(args.reference))
    else:
        proofs = probes_by_symbol()
    linked = set()
    referenced = set(uses) | set(proofs)
    # Include the containing class when a probe exercises a nested private method.
    referenced.update(name.rpartition(".")[0] for name in tuple(referenced))
    if not args.contracts:
        print("symbol\tkind\tsource\tline\texplicit_plugin_imports\tbehavior_probe")
    declarations = defaultdict(list)
    records = []
    for path in sources:
        rel = path.relative_to(args.reference)
        module = ".".join(rel.with_suffix("").parts).removesuffix(".__init__")
        tree = parse(path)
        exports = explicit_exports(tree)
        prefix = module + "."
        local_names = {name[len(prefix):] for name in referenced if name.startswith(prefix)}
        local_names.update(exports or ())
        for name, node, kind in [("", tree, "module"), *symbols(tree.body, referenced=local_names)]:
            line = getattr(node, "lineno", 1)
            symbol = module + ("." + name if name else "")
            if kind != "overload" and symbol in proofs:
                linked.add(symbol)
            if args.contracts:
                record = contract_record(symbol, kind, node, proofs.get(symbol))
                if args.current:
                    annotate_current(record)
                record.update(reference_commit=COMMIT if args.current else REFERENCE,
                              native_source=rel.as_posix(), line=line,
                              fixed_plugin_imports=sorted(uses[symbol]))
                record["listed_in_module_all"] = None if exports is None or not name else name in exports
                if exports is not None and not name:
                    record["module_all"] = sorted(exports)
                if args.observe_loader:
                    if name:
                        declarations[module].append(name)
                    else:
                        declarations[module] = []
                    records.append((module, name, record))
                else:
                    print(json.dumps(record, ensure_ascii=False))
                continue
            print(
                symbol,
                kind,
                rel.as_posix(),
                line,
                ",".join(sorted(uses[symbol])),
                proofs[symbol][-1] if kind != "overload" and symbol in proofs else "unverified",
                sep="\t",
            )
    check_probe_targets(proofs, linked)
    if args.observe_loader:
        from surface_observation import observe

        digest, observations = observe(
            declarations, args.observe_loader, worker=args.worker, expected_digest=args.worker_sha256,
            explicit_imports=[symbol for symbol, consumers_ in uses.items() if consumers_],
        )
        for module, name, record in records:
            observation = observations[module]
            state = observation["module"]
            if state == "imported" and name:
                state = observation["members"][name]
                if name in observation["dynamic"]:
                    record["explicit_lookup"] = observation["dynamic"][name]
            record.update(worker_lookup=state, probe_worker_sha256=digest)
            if args.worker:
                record["source_worker_sha256"] = args.worker_sha256
            if "error_type" in observation:
                record["import_error_type"] = observation["error_type"]
            print(json.dumps(record, ensure_ascii=False))


if __name__ == "__main__":
    main()
