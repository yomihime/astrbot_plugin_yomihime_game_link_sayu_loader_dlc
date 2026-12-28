"""Open and retire the current command's reply, resource and data scopes."""

import asyncio
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar

from player_sources import FORM_CAPABILITY, REMOTE_FORM_PORTS
from plugin_bindings import _current as binding_owner, binding_scope
from port_errors import Unsupported
from reply_stream import reply_channel
from resource_httpx import stream_scope
from service_settings import management_scope
from target_transport import command_reply, current_reply


_sender = ContextVar("command_sender", default=None)


def take_sender(event):
    """Consume only the first command's verified input, never a plugin-created Event."""
    snapshot = _sender.get()
    if snapshot is None:
        return None
    owner, route, nickname = snapshot
    if (owner is not binding_owner.get() or owner.task is not asyncio.current_task()
            or route is not current_reply() or not route.matches(event)
            or owner.subscription_event != (event.bot_self_id, event.msg_id)
            or event.msg_id != route.message or event.sender.get("nickname") != nickname):
        return None
    _sender.set(None)
    return owner, nickname


@contextmanager
def delivery_scope(
    profile, request, *, player_write=None, conversation=None, reads=None, saved_reads=None
):
    event = request["event"]
    capability = request.get("capability_id")
    owner = (
        request.get("owner_action") is True
        and request["private_image"] is True
        and capability in (profile.OWNER_WRITES or ())
        and event.get("conversation_kind") == "direct"
        and not event.get("group_id")
        and bool(event.get("actor_id") and event.get("adapter_id"))
    )
    # Ordinary commands never need a game-specific route or an account port.
    remote = owner and capability == FORM_CAPABILITY
    account = owner and capability == "account"
    if remote:
        if (profile.MODULE_ROUTE, capability) not in REMOTE_FORM_PORTS:
            raise Unsupported("account form unavailable for this profile")
        if not (profile.OFFLINE or getattr(profile, "PUBLIC_RESOURCES_ONLY", False)):
            raise Unsupported("protected account requests require an isolated worker")
    if conversation is not None and not account:
        raise Unsupported(
            "interactive account delivery requires a private account command"
        )
    dialogue = request.get("dialogue_invocation")
    public = (
        request.get("public_command") is True
        and request["private_image"] is False
        and capability == "query"
        and event.get("conversation_kind") in ("direct", "group")
        and bool(event.get("actor_id") and event.get("adapter_id") and event.get("message_id"))
        and bool(event.get("group_id")) == (event["conversation_kind"] == "group")
    )
    ordered = request.get("ordered_reply") is True
    if (request.get("attachments") or event.keys() & {"sender_name", "group_role", "text_offset"}) and not ordered:
        raise Unsupported("command metadata requires a bound host input")
    if (dialogue is not None or ordered) and (
        not (owner or public) or remote or conversation is not None
    ):
        raise Unsupported("interactive replies require a bound command")

    with ExitStack() as stack:
        io_lock = stack.enter_context(reply_channel())
        if conversation is not None:
            stack.enter_context(conversation.open(event))
        elif (owner or public) and event.get("message_id"):
            stack.enter_context(command_reply(event, ordered=ordered))
        if remote:
            from player_form_client import form_client

            stack.enter_context(form_client())
        stack.enter_context(management_scope())
        stack.enter_context(stream_scope())
        if reads is not None:
            stack.enter_context(reads.scope())
        stack.enter_context(
            binding_scope(
                event.get("actor_id"),
                event.get("adapter_id"),
                request["private_image"],
                preferences=owner,
                plugin_data=owner and capability == "direct",
                uid_read=owner,
                uid_write=owner,
                account_records=account or remote,
                mcp_credentials=account and getattr(profile, "MCP_VAULT", False) is True,
                # Only the local account command can store subscription preferences.
                subscription_event=(
                    event.get("bot_self_id", ""),
                    event.get("message_id", ""),
                )
                if account
                else None,
            )
        )
        if account and ordered and event.get("sender_name") and current_reply() is not None:
            # Only command_input supplies a nickname. Do not retain the request,
            # message text, attachments, or any account material.
            token = _sender.set((binding_owner.get(), current_reply(), event["sender_name"]))
            stack.callback(_sender.reset, token)
        nonce = request.get("player_invocation")
        if "subject_invocation" in request:
            from .subjects import subject_scope

            if not ordered:
                raise Unsupported("membership comparison requires a bound command")
            stack.enter_context(subject_scope(request["subject_invocation"], player_write))
        if "service_invocation" in request:
            from plugin_service_reads import service_channel

            if not owner or capability != "direct":
                raise Unsupported("service reads require the private direct command")
            stack.enter_context(service_channel(request, player_write))
        if (account or remote) and nonce is not None and player_write is not None:
            from player_http import player_scope

            stack.enter_context(
                player_scope(
                    profile.MODULE_ROUTE,
                    nonce,
                    player_write,
                    event["actor_id"],
                    event["adapter_id"],
                    policies=getattr(profile, "PLAYER_POLICIES", ()),
                    saved_reads=saved_reads,
                )
            )
        if dialogue is not None:
            from plugin_interaction import CommandDialogue

            stack.enter_context(
                CommandDialogue(
                    dialogue, player_write, event, io_lock
                ).open()
            )
        yield
