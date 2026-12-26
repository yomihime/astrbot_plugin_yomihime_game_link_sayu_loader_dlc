"""Local boundaries for the generation-specific AI media tools."""

import re

from port_errors import Unsupported
from target_transport import current_reply, require_reply


def require_tool_reply(ctx, target=None):
    from gsuid_core.bot import Bot
    from gsuid_core.ai_core.inbox.turn import current_turn
    from gsuid_core.ai_core.planning.runtime import get_plan_context

    deps = ctx.deps
    bot, ev = deps.bot, deps.ev
    route = current_reply()
    if (not deps.allow_user_outbound or not isinstance(bot, Bot) or bot._retired or bot._delegates_delivery
            or route is None or bot._reply_route is not route or ev is None):
        raise Unsupported("AI media delivery requires the active command's reply bot")
    if (target is not None and str(target) != str(ev.user_id)
            or deps.extra.get("delivery_wake") or deps.extra.get("at_user_id") not in (None, "", ev.user_id)
            or deps.parent_session_id and deps.parent_session_id != ev.session_id):
        raise Unsupported("cross-session AI delivery requires host authorization")
    turn = current_turn()
    if get_plan_context() is not None or (turn and (
            turn.superseded or turn.has_failure_receipt or turn.session_id != ev.session_id)):
        raise Unsupported("AI delivery requires an active local conversation without a pending failure receipt")
    require_reply(route, ev, ev.user_type, ev.group_id or ev.user_id)
    require_reply(route, bot.ev, bot.ev.user_type, bot.ev.group_id or bot.ev.user_id)
    return bot


def plain_speech(text, error_pattern):
    """Only deliver a single plain bubble without invoking another AI agent."""
    from gsuid_core.ai_core.agent_errors import strip_framework_user_leaks
    from gsuid_core.ai_core.protocol_text import (
        _RESOURCE_HANDLE_RE, _strip_special_control_tokens, _strip_tool_call_artifacts, remainder_after_protocol_tags,
    )

    speech = strip_framework_user_leaks(remainder_after_protocol_tags(text).strip())
    if error_pattern.search(speech):
        speech = "脑子转不动了，等下再说。"
    speech = _strip_special_control_tokens(_strip_tool_call_artifacts(speech)).strip()
    if (not speech or speech != text.strip() and not error_pattern.search(text)
            or _RESOURCE_HANDLE_RE.search(speech)
            or re.search(r"[\n\r<>\x60]|(?:^|\s)@|\[CQ:|!\[", speech)):
        raise Unsupported("structured AI speech requires the host delivery pipeline")
    return speech


# Takumi is local. Never feed it a remote or filesystem image in place of a
# resolved data URI, even for attributes the upstream embedder skips.
_SOURCES = re.compile(
    r"""(?:<(?:img|image)\b[^>]*?\b(?:href|src)\s*=\s*|\burl\(\s*|!\[[^]]*\]\(\s*)["']?([^'"\s)>]+)""",
    re.I | re.S,
)


def require_inline_images(content):
    for match in _SOURCES.finditer(content):
        if not match[1].startswith("data:image/"):
            raise Unsupported("external image embedding requires an authorized media source")


def require_local_image(manager, image_id):
    if image_id.startswith(("res_", "http", "icon:", "file:", "link:")):
        raise Unsupported("remote images and Kanban artifacts require a host resolver")
    if manager.has(image_id):
        value = manager.peek(image_id)
        if isinstance(value, str) and not value.startswith(("base64://", "data:image/")):
            raise Unsupported("image resource is not a local inline image")


async def render_markdown(*, md, css, **options):
    from gsuid_core import _render_scope
    from gsuid_core.utils.html_render import _sync_render_md

    require_inline_images(md)
    return await _render_scope.run(
        _sync_render_md, md, css=css, allow_refit=True, jpeg_quality=100, font_families=None, **options
    )
