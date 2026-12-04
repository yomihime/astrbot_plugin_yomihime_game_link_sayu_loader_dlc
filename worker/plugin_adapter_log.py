"""Adapter log frames for the pinned gsuid_core.gs_logger protocol."""

from collections import Counter

from msgspec import Struct, json
from starlette.websockets import WebSocketDisconnect, WebSocketState

from plugin_messages import Message, MessageSend

def log_segment(type, content):
    return Message(f"log_{type}", content)


class GsLogger:
    def __init__(self, bot_id, ws):
        self.bot_id = bot_id
        self.bot = ws

    def get_msg_send(self, type, msg):
        return MessageSend(bot_id=self.bot_id, content=[log_segment(type, msg)])

    async def _send(self, payload):
        socket = self.bot
        if socket is None or socket.application_state != WebSocketState.CONNECTED:
            return
        try:
            await socket.send_bytes(payload)
        except WebSocketDisconnect:
            self.bot = None
        except RuntimeError as exc:
            if (
                socket.application_state == WebSocketState.CONNECTED
                and "Unexpected ASGI message" not in str(exc)
            ):
                raise
            self.bot = None

    async def info(self, msg):
        await self._send(json.encode(self.get_msg_send("INFO", msg)))

    async def warning(self, msg):
        await self._send(json.encode(self.get_msg_send("WARNING", msg)))

    async def error(self, msg):
        await self._send(json.encode(self.get_msg_send("ERROR", msg)))

    async def success(self, msg):
        await self._send(json.encode(self.get_msg_send("SUCCESS", msg)))


class _SegmentKind(Struct):
    type: str


class _FrameKinds(Struct):
    content: list[_SegmentKind]


class LocalLogAdapter:
    """Discard message data, retaining only counts for the management inventory."""

    application_state = WebSocketState.CONNECTED
    levels = {
        f"log_{level}": level for level in ("INFO", "WARNING", "ERROR", "SUCCESS")
    }

    def __init__(self):
        self.counts = Counter()

    async def send_bytes(self, payload):
        frame = json.decode(payload, type=_FrameKinds)
        if len(frame.content) == 1 and frame.content[0].type in self.levels:
            self.counts[self.levels[frame.content[0].type]] += 1
