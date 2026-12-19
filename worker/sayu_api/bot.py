"""Bot session, receive modes and outbound delivery."""

import asyncio
import base64
import inspect
import re
import sys
from collections.abc import Mapping
from enum import StrEnum

from plugin_adapter_log import GsLogger, LocalLogAdapter
from plugin_interaction import Conversation, ReplyState
from .replies import append_segment, check_frames, decorate
from .segments import MessageSegment, _image_bytes
from plugin_messages import Button, Event, Message
from plugin_outbound import forward_frames, without_direct_at
from plugin_user_language import bot_get_lang, bot_t
from target_transport import UnsupportedMessage, require_reply

_MAX_TEXT = 4096
_MAX_PARTS = 32
_adapter_log = LocalLogAdapter()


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


class Bot(ReplyState):
    get_lang = bot_get_lang
    t = bot_t

    def __init__(
        self,
        bot=None,
        ev=None,
        *,
        is_command=False,
        target_transport=None,
        interaction=None,
    ):
        self._is_command = is_command
        self._lang = None
        self.ev = ev if ev is not None else Event()
        self.bot = bot
        self.bot_id = self.ev.bot_id
        self.bot_self_id = self.ev.bot_self_id
        self.uid = self.ev.user_id or "0"
        self.bid = self.bot_id or "0"
        self.temp_gid = (
            self.uid if self.ev.user_type == "direct" else self.ev.group_id or "0"
        )
        self.session_id = f"{self.bid}%%%{self.temp_gid}%%%{self.uid}"
        self._target_transport = target_transport
        self._reply_route = None
        self._retired = False
        self._dispatched = False
        self._record_reply = None
        self._interaction = interaction
        self._prompts = None
        self.receive_tag = False
        self.mutiply_tag = False
        self._waiting = False
        self.init_replies()
        self.messages = []
        self.delivery_attempted = False
        self.part_count = 0
        self._local_logger = (
            GsLogger(self.bot_id, _adapter_log) if bot is None else None
        )
        self.image_size = 0
        self.text_size = 0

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
            event._identity(),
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
            require_reply(self._reply_route, self.ev, target_type, target_id)
            if (
                (send_source_group and send_source_group != self.ev.group_id)
                or (sender_id and sender_id != self.ev.user_id)
            ):
                raise UnsupportedMessage("target metadata or recall unsupported")
            return await self._send(
                message, bool(at_sender and sender_id), None, wait_recall, targeted=True
            )
        if at_sender or sender_id or send_source_group or wait_recall:
            raise UnsupportedMessage("target metadata or recall unsupported")
        if isinstance(self._interaction, Conversation):
            target = self._interaction.target
            if (target_type, target_id) != (target.kind, target.recipient):
                raise UnsupportedMessage("recipient is outside the active conversation")
            return await self._send(message, False, None, False, targeted=True)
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
        self.delivery_attempted = True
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
        if self._interaction is None and self._prompts is None:
            raise UnsupportedMessage("host interactive replies unavailable")
        with self.register_wait(is_mutiply):
            if self._prompts is not None or isinstance(self._interaction, Conversation):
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
                    if not await self._prompts.ask(self, timeout):
                        if is_mutiply:
                            raise TimeoutError
                        return None
                if is_mutiply:
                    return await self.wait_multiple(timeout)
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
            self.validate_reply(event)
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

    def _append(self, value, output, depth=0):
        if isinstance(value, (list, tuple)):
            for part in value:
                self._append(part, output, depth)
            return
        self.part_count += 1
        if self.part_count > _MAX_PARTS:
            raise UnsupportedMessage("too many message parts")
        if isinstance(value, Message):
            if value.type == "node":
                if depth >= 8 or not isinstance(value.data, list):
                    raise UnsupportedMessage("unsupported forward node")
                children = []
                self._append(value.data, children, depth + 1)
                output.append({"node": children})
                return
            kind, value = value.type, value.data
        elif isinstance(value, str) and value.startswith("file://"):
            raise UnsupportedMessage(
                "adapter-local image references cannot be delivered"
            )
        elif isinstance(value, str) and not value.startswith("base64://"):
            kind = "text"
        else:
            kind = "image"

        if kind == "text" and isinstance(value, str):
            # Ordered replies can carry spacing between segments. Legacy
            # document blocks each require their own visible text.
            ordered = self._reply_route is not None and self._reply_route.ordered
            if not value or (not ordered and not value.strip()):
                return
            if re.search(r"ygl[scl]1_[0-9a-f]{64}", value):
                raise UnsupportedMessage(
                    "host credential references cannot be exported"
                )
            self.text_size += len(value)
            if self.text_size > (16384 if ordered else _MAX_TEXT):
                raise UnsupportedMessage("text exceeds response limit")
            output.append({"text": value})
        elif kind == "image":
            raw = _image_bytes(value, animated=bool(self._reply_route and self._reply_route.ordered))
            self.image_size += len(raw)

            from sayu_compat import MAX_INPUT_IMAGE_BYTES

            if self.image_size > MAX_INPUT_IMAGE_BYTES:
                raise UnsupportedMessage("images exceed response limit")
            output.append({"image": base64.b64encode(raw).decode("ascii")})
        elif depth == 0 and self._reply_route is not None:
            append_segment(self._reply_route, self.ev, kind, value, output)
        else:
            raise UnsupportedMessage("unsupported message segment")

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

    async def _send_interactive(self, original, message, metadata, *, targeted=False):
        delivered = await self._interaction.send(self.ev, message)
        if self._record_reply is not None:
            self._record_reply(original, delivered, metadata, targeted=targeted)
        self._count_send(1)

    async def send(
        self, message, at_sender=False, extra_metadata=None, wait_recall=False
    ):
        return await self._send(message, at_sender, extra_metadata, wait_recall, targeted=False)

    async def _send(self, message, at_sender, extra_metadata, wait_recall, *, targeted):
        if self._retired:
            raise UnsupportedMessage("command has ended")
        self.delivery_attempted = True
        original = message
        ev = self.ev
        automatic = not targeted and self._should_auto_decorate(extra_metadata)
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
        if wait_recall and not (route and route.ordered and route.connection):
            raise UnsupportedMessage("host recall capability is unknown")
        if extra_metadata and (
            not isinstance(extra_metadata, Mapping)
            or not (self._record_reply or self._dispatched and route and route.ordered)
        ):
            raise UnsupportedMessage("host reply metadata unavailable")
        if at_sender and self.ev.user_id and self.ev.user_type != "direct" and not (
            route and route.ordered
        ):
            raise UnsupportedMessage("host reply cannot mention the sender")
        if self._dispatched:
            adapter = sys.modules["gsuid_core.bot"]
            message = await adapter.convert_message(message, ev.real_bot_id, ev.bot_self_id)
            if ev.real_bot_id in adapter.enable_markdown_platform:
                message = await adapter.to_markdown(message, None, ev.real_bot_id)
        elif isinstance(message, list) and all(isinstance(item, str) for item in message):
            message = MessageSegment.node(message)
        if self.ev.user_type == "direct":
            parts = message if isinstance(message, (list, tuple)) else [message]
            message = []
            for part in parts:
                if isinstance(part, Message):
                    cleaned, _ = without_direct_at([part])
                    message.extend(cleaned)
                else:
                    message.append(part)
        if isinstance(self._interaction, Conversation):
            await self._send_interactive(original, message, extra_metadata, targeted=targeted)
            return
        outgoing = []
        previous = self.part_count, self.text_size, self.image_size
        try:
            self._append(message, outgoing)
            mode = (
                sys.modules["gsuid_core.bot"].enable_forward
                if self._dispatched
                else "允许"
            )
            frames = forward_frames(outgoing, mode)
            decorate(frames, route, ev, explicit=at_sender, automatic=automatic)
            if route is not None and route.ordered:
                # A forward may become separate frames or one joined frame.
                # Only the final frame boundaries determine whether it is empty.
                for frame in frames:
                    if not any(
                        part.get("text", "").strip() or part.keys() & {"image", "audio", "video", "file", "node"}
                        for part in frame
                    ):
                        raise UnsupportedMessage("empty command frame")
                    if any(
                        "text" in child and not child["text"].strip()
                        for part in frame for child in part.get("node", ())
                    ):
                        raise UnsupportedMessage("empty forward entry")
                check_frames([*route.frames, *frames])
            if outgoing and self._record_reply is not None:
                self._record_reply(original, outgoing, extra_metadata, targeted=targeted)
            # The conversion step owns image counts, even when a later
            # forward policy splits, collapses or suppresses the message.
            self._count_send(len(frames))
            if outgoing and not frames:
                self.delivery_attempted = False
        except Exception:
            self.part_count, self.text_size, self.image_size = previous
            raise
        if route is not None and route.ordered:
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
        self.delivery_attempted = True
        if not option_list:
            if reply:
                await self.send(reply, at_sender)
            return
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
