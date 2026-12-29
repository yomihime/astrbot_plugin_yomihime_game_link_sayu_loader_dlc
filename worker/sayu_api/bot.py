"""Bot session, receive modes and outbound delivery."""

import asyncio
import inspect
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable

from plugin_adapter_log import GsLogger, LocalLogAdapter
from plugin_interaction import Conversation, ReplyState
from .replies import FrameEncoder, check_frames, decorate
from .segments import MessageSegment
from plugin_messages import Button, Event
from plugin_outbound import forward_frames
from plugin_user_language import bot_get_lang, bot_t
from target_transport import UnsupportedMessage, require_reply

_adapter_log = LocalLogAdapter()


@runtime_checkable
class SessionWaiterProtocol(Protocol):
    bot_id: str
    session_id: str
    receive_tag: bool
    mutiply_tag: bool
    resp: list[Event]
    mutiply_resp: list[Event]

    def set_event(self) -> None: ...
    def set_mutiply_event(self) -> None: ...


def adapter_log():
    return _adapter_log


def adapter_log_counts():
    return dict(_adapter_log.counts)


def reset_adapter_log():
    global _adapter_log
    _adapter_log = LocalLogAdapter()


def count_adapter_error():
    _adapter_log.counts["ERROR"] += 1


def call_bot():
    """Find the nearest Bot argument on this call stack, as in gsuid_core.bot."""
    frame = sys._getframe(1)
    try:
        while frame is not None:
            arguments = inspect.getargvalues(frame)
            for name in arguments.args:
                value = arguments.locals[name]
                if isinstance(value, Bot):
                    return value
            frame = frame.f_back
    finally:
        del frame
    from gsuid_core.i18n import t

    raise ValueError(t("[GsCore] 当前Session中未找到可用Bot实例..."))


class BotReceiveMode(StrEnum):
    IDLE = "idle"
    SINGLE = "single"
    MULTI = "multi"


@dataclass
class ReplyUsage:
    """One budget for all callbacks of the same input, including after a flush."""

    parts: int = 0
    text: int = 0
    images: int = 0


class Bot(ReplyState):
    get_lang = bot_get_lang
    t = bot_t

    def __init__(self, bot, ev, *, is_command=False):
        self._is_command = is_command
        self._lang = None
        self.ev = ev
        self.bot = bot
        self.bot_id = self.ev.bot_id
        self.bot_self_id = self.ev.bot_self_id
        self.uid = self.ev.user_id or "0"
        self.bid = self.bot_id or "0"
        self.temp_gid = (
            self.uid if self.ev.user_type == "direct" else self.ev.group_id or "0"
        )
        self.session_id = f"{self.bid}%%%{self.temp_gid}%%%{self.uid}"
        self._target_transport = None
        self._reply_route = None
        self._retired = False
        self._dispatched = False
        self._record_reply = None
        self._interaction = None
        self._http_command = False
        self._prompts = None
        self.receive_tag = False
        self.mutiply_tag = False
        self._waiting = False
        self._init_replies()
        self.messages = []
        self.delivery_attempted = False
        self._usage = ReplyUsage()
        self._local_logger = (
            GsLogger(self.bot_id, _adapter_log) if bot is None else None
        )

    @property
    def part_count(self):
        return self._usage.parts

    @property
    def text_size(self):
        return self._usage.text

    @property
    def image_size(self):
        return self._usage.images

    @classmethod
    def _bound(cls, bot=None, ev=None, *, is_command=False, interaction=None, target_transport=None):
        instance = cls(bot, ev if ev is not None else Event(), is_command=is_command)
        instance._local_waiters = None
        instance._interaction = interaction
        instance._http_command = is_command and isinstance(interaction, Conversation) and interaction.http
        instance._target_transport = target_transport
        return instance

    @property
    def logger(self):
        return self.bot.logger if self.bot is not None else self._local_logger

    @property
    def _delegates_delivery(self):
        # A registered adapter supplies identity and connection state. The
        # current conversation still owns the only authorized reply channel.
        return (
            self.bot is not None
            and self.bot is not getattr(self._interaction, "connection", None)
            and self.bot is not getattr(self._reply_route, "connection", None)
        )

    async def ban(self, user_id, group_id, duration, target_type=None, target_id=None):
        if self.ev.task_event is not None:
            return
        if self.bot is None:
            raise UnsupportedMessage("moderation requires an authorized adapter")
        if target_type is None:
            target_type = self.ev.user_type
        # Native Bot forwards the affected user as the adapter's target.
        await self.bot.ban(
            user_id,
            group_id,
            duration,
            target_type,
            str(user_id),
            self.ev.real_bot_id,
            self.bot_self_id,
        )

    async def unsend(self, message_id, target_type=None, target_id=None):
        if message_id is None or message_id == [] or self.ev.task_event is not None:
            return
        if self.bot is None:
            raise UnsupportedMessage("recall requires an authorized adapter")
        if target_type is None:
            target_type = self.ev.user_type
            target_id = self.ev.user_id if target_type == "direct" else self.ev.group_id
        await self.bot.unsend(
            message_id, target_type, target_id, self.ev.real_bot_id, self.bot_self_id
        )

    @property
    def receive_mode(self):
        if self.mutiply_tag:
            return BotReceiveMode.MULTI
        return BotReceiveMode.SINGLE if self.receive_tag else BotReceiveMode.IDLE

    @staticmethod
    def _interaction_identity(event):
        return (
            event.WS_BOT_ID,
            event.bot_id,
            event.bot_self_id,
            event.user_id,
            event.group_id,
            event.user_type,
            event.real_bot_id,
            event.user_pm,
            event.sender.get("role"),
        )

    async def target_send(
        self,
        message,
        target_type,
        target_id,
        at_sender=False,
        sender_id="",
        send_source_group=None,
        wait_recall=False,
    ):
        if self._retired:
            raise UnsupportedMessage("command has ended")
        previous_attempt = self.delivery_attempted
        self.delivery_attempted = True
        if self._delegates_delivery:
            return await self.bot.target_send(
                message,
                target_type,
                target_id,
                self.ev.real_bot_id,
                self.ev.bot_self_id,
                self.ev.msg_id,
                at_sender,
                sender_id,
                send_source_group,
                wait_recall=wait_recall,
            )
        if self._reply_route is not None:
            if (
                (send_source_group and send_source_group != self.ev.group_id)
                or (sender_id and sender_id != self.ev.user_id)
            ):
                raise UnsupportedMessage("target metadata or recall unsupported")
            route = self._reply_route
            if route.group and target_type == "direct" and target_id == route.actor:
                from plugin_notifications import current_delivery

                require_reply(route, self.ev, "group", route.group)
                delivery = current_delivery()
                if delivery is None or at_sender or wait_recall:
                    raise UnsupportedMessage("private delivery grant required")
                return await delivery.send(message, route.adapter, route.receiver, target_type, target_id)
            require_reply(route, self.ev, target_type, target_id)
            self.delivery_attempted = previous_attempt
            return await self._send(
                message, bool(at_sender and sender_id), None, wait_recall, target_sender=sender_id or ""
            )
        if at_sender or sender_id or send_source_group or wait_recall:
            raise UnsupportedMessage("target metadata or recall unsupported")
        if self._http_command:
            # Bot.target_send has no HTTP task event in GsCore. A local result
            # must never stand in for a separately authorized platform send.
            raise UnsupportedMessage("HTTP tasks cannot authorize a targeted send")
        if isinstance(self._interaction, Conversation):
            target = self._interaction.target
            if (target_type, target_id) != (target.kind, target.recipient):
                raise UnsupportedMessage("recipient is outside the active conversation")
            self.delivery_attempted = previous_attempt
            return await self._send(message, False, None, False, target_sender="")
        if self._target_transport is None:
            raise UnsupportedMessage("host target delivery unavailable")
        await self._target_transport.send(target_type, target_id, message)

    async def receive_resp(
        self,
        reply=None,
        option_list=None,
        unsuported_platform=False,
        is_mutiply=False,
        is_recive=True,
        timeout=60,
        sep="\n",
        command_tips="请输入以下命令之一:",
        command_start_text="",
        at_sender=False,
    ):
        if not is_mutiply and not is_recive:
            if option_list and reply is None:
                reply = f"请在{timeout}秒内做出选择..."
            return await self.send_option(
                reply,
                option_list,
                unsuported_platform,
                sep,
                command_tips,
                command_start_text,
                at_sender,
            )
        self.delivery_attempted = True
        local = self._interaction is None and self._prompts is None
        if local and (reply or option_list or not self._can_wait_locally()):
            raise UnsupportedMessage("host interactive replies unavailable")
        with self._register_wait(is_mutiply):
            if local or self._prompts is not None or isinstance(self._interaction, Conversation):
                if not local:
                    (self._prompts or self._interaction).check()
                if option_list and reply is None:
                    reply = f"请在{timeout}秒内做出选择..."
                await self.send_option(
                    reply,
                    option_list,
                    unsuported_platform,
                    sep,
                    command_tips,
                    command_start_text,
                    at_sender,
                )
                if self._prompts is not None:
                    return await self._prompts.receive(self, is_mutiply, timeout)
                if is_mutiply:
                    return await self._wait_multiple(timeout)
                return await self.wait_for_key(timeout)

            # The pull transport supplies one complete event at a time.
            if (
                option_list
                or at_sender
                or (reply is not None and not isinstance(reply, str))
            ):
                raise UnsupportedMessage("interactive port accepts plain prompts only")
            if reply:
                await self._interaction.prompt(reply)
            try:
                event = await asyncio.wait_for(
                    self._interaction.receive(is_mutiply), timeout
                )
            except TimeoutError:
                if is_mutiply:
                    raise
                return None
            self._validate_reply(event)
            if not is_mutiply:
                self.ev = event
            return event

    async def receive_mutiply_resp(
        self,
        reply=None,
        option_list=None,
        unsuported_platform=False,
        timeout=60,
        sep="\n",
        command_tips="请输入以下命令之一:",
        command_start_text="",
    ):
        return await self.receive_resp(
            reply,
            option_list,
            unsuported_platform,
            True,
            True,
            timeout,
            sep,
            command_tips,
            command_start_text,
        )

    def _should_auto_decorate(self, extra_metadata):
        if not self._is_command:
            return False
        if extra_metadata is None:
            return True
        return (
            extra_metadata.get("proactive") is not True
            and extra_metadata.get("speech_channel", "command") == "command"
        )

    def _count_send(self, frames):
        if self._dispatched:
            from gsuid_core.global_val import get_platform_val

            counters = get_platform_val(self.ev.real_bot_id, self.ev.bot_self_id)
            counters["send"] += frames

    async def send(
        self, message, at_sender=False, extra_metadata=None, wait_recall=False
    ):
        return await self._send(message, at_sender, extra_metadata, wait_recall)

    async def _send(self, message, at_sender, extra_metadata, wait_recall, *, target_sender=None):
        if self._retired:
            raise UnsupportedMessage("command has ended")
        previous_attempt = self.delivery_attempted
        self.delivery_attempted = True
        original = message
        ev = self.ev
        if target_sender and target_sender != ev.user_id:
            raise UnsupportedMessage("reply sender is outside the active command")
        # An explicit target with no sender differs from an ordinary reply.
        sender = ev.user_id if target_sender is None else target_sender
        automatic = target_sender is None and self._should_auto_decorate(extra_metadata)
        if self._delegates_delivery:
            return await self.bot.target_send(
                message,
                ev.user_type,
                ev.user_id if ev.user_type == "direct" else ev.group_id,
                ev.real_bot_id,
                self.bot_self_id,
                ev.msg_id,
                at_sender,
                ev.user_id,
                ev.group_id,
                ev.task_id,
                ev.task_event,
                extra_metadata=extra_metadata,
                wait_recall=wait_recall,
                auto_decorate=automatic,
                quote_msg_id=ev.msg_id if automatic else "",
            )
        route = self._reply_route
        if route is not None:
            require_reply(route, ev, ev.user_type, ev.group_id or ev.user_id)
        if wait_recall and not self._http_command and not (route and route.ordered and route.connection):
            raise UnsupportedMessage("host recall capability is unknown")
        if extra_metadata and (
            not isinstance(extra_metadata, Mapping)
            or not (self._record_reply or self._dispatched and route and route.ordered)
        ):
            raise UnsupportedMessage("host reply metadata unavailable")
        if at_sender and not self._http_command and self.ev.user_id and self.ev.user_type != "direct" and not (
            route and route.ordered
        ):
            raise UnsupportedMessage("host reply cannot mention the sender")
        if isinstance(message, (list, tuple)) and not message:
            raise UnsupportedMessage("empty reply")
        if self._dispatched:
            adapter = sys.modules["gsuid_core.bot"]
            message = await adapter.convert_message(message, ev.real_bot_id, ev.bot_self_id)
            if ev.real_bot_id in adapter.enable_markdown_platform:
                message = await adapter.to_markdown(message, None, ev.real_bot_id)
        elif isinstance(message, list) and all(isinstance(item, str) for item in message):
            message = MessageSegment.node(message)
        mode = sys.modules["gsuid_core.bot"].enable_forward if self._dispatched else "允许"
        selected = forward_frames(message, mode, direct=ev.user_type == "direct")
        if message and not selected:
            self.delivery_attempted = previous_attempt
        if isinstance(self._interaction, Conversation):
            results = None
            if self._http_command:
                results = self._interaction.project(ev, selected, at_sender, automatic)
            else:
                await self._interaction.send_frames(ev, selected)
            if self._record_reply is not None:
                self._record_reply(original, message, extra_metadata, sender_id=sender)
            self._count_send(len(selected))
            if results:
                self._interaction.publish(results)
            return
        encoder = FrameEncoder(
            bool(route and route.ordered), route, ev,
            self.part_count, self.text_size, self.image_size,
        )
        frames = [encoder.encode(frame) for frame in selected]
        decorate(frames, route, ev, explicit=at_sender, automatic=automatic)
        if encoder.ordered:
            check_frames([*route.frames, *frames])
        if message and self._record_reply is not None:
            self._record_reply(original, message, extra_metadata, sender_id=sender)
        self._count_send(len(frames))
        self._usage.parts = encoder.count
        self._usage.text = encoder.characters
        self._usage.images = encoder.image_bytes
        if route is not None and route.ordered:
            if route.frames and route.pending_parts is not self.messages:
                raise UnsupportedMessage("overlapping ordered reply buffers")
            route.pending_parts = self.messages
            route.frames.extend(frames)
        for frame in frames:
            self.messages.extend(frame)
        # The SDK exposes no platform recall IDs. The native adapter returns
        # an empty list on an opt-in send once lack of receipts is known.
        return [] if wait_recall else None

    async def send_option(
        self,
        reply=None,
        option_list=None,
        unsuported_platform=False,
        sep="\n",
        command_tips="请输入以下命令之一:",
        command_start_text="",
        at_sender=False,
    ):
        if not option_list:
            if reply:
                await self.send(reply, at_sender)
            return
        self.delivery_attempted = True
        if reply is None:
            reply = "请在60秒内做出选择..."
        if self._dispatched:
            adapter = sys.modules["gsuid_core.bot"]
            if self.ev.real_bot_id in adapter.enable_buttons_platform:
                raise UnsupportedMessage("interactive buttons require an adapter button port")
            reply = await adapter.convert_message(reply, self.bot_id, self.bot_self_id)
        # The native text-only adapter prints action data only on explicit fallback.
        if not unsuported_platform:
            await self.send(reply, at_sender)
            return
        choices = []
        for row in option_list:
            for option in row if isinstance(row, list) else [row]:
                if isinstance(option, Button):
                    option = option.data
                if not isinstance(option, str):
                    raise UnsupportedMessage("unsupported button")
                choices.append(command_start_text + option)
        if isinstance(reply, list) and all(isinstance(item, str) for item in reply):
            reply = MessageSegment.node(reply)
        await self.send(
            [*(reply if isinstance(reply, list) else [reply]),
             MessageSegment.text(f"\n{command_tips}\n" + sep.join(choices))],
            at_sender,
        )
