"""Shared native and worker observations for local AI declarations and message helpers."""

from dataclasses import asdict
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace
from typing import get_args
from unittest.mock import patch


def probes(script):
    return (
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
        ("ai_core.hooks.models", script, "AgentHookContext.delivered_text"),
        ("ai_core.memory.retrieval.types", script, "Episode.is_chunk"),
        ("ai_core.rag.base", script, "get_dense_score_scale scale_dense_threshold calibrate_dense_score"),
        ("ai_core.rag.embedding.base", script, "EmbeddingProvider.dense_score_scale"),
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
            (True, False, "other", "file"),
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
