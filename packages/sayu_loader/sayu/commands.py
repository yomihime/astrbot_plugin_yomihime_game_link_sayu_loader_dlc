"""Project worker messages into SDK documents and invoke command handlers."""

import asyncio
import base64

from .. import _api_v2 as ygl
from .player_sources import FORM_CAPABILITY
from .replies import UnsupportedProjection, command_reply


def text_blocks(parts, subject):
    # GenericDisplayRenderer turns embedded control characters into spaces.
    # One DTO line must produce exactly one output line, including blank rows.
    joined = "\n\n".join(parts).replace("\r\n", "\n").replace("\r", "\n")
    lines = joined.split("\n")
    if (
        len(lines) + 2 > 200
        or len("Sayu Loader\n" + subject + "\n" + joined) > 6000
        or any((ord(c) < 32 and c != "\n") or c in "\u2028\u2029" for c in joined)
    ):
        raise UnsupportedProjection("text exceeds the host display limits")
    blocks = []
    start = 0
    while start < len(lines):
        if len(blocks) >= 32:
            raise UnsupportedProjection("text exceeds the host block limit")
        if not lines[start].strip():
            if lines[start].strip(" "):
                raise UnsupportedProjection("unsupported spacing characters")
            blocks.append(ygl.TextBlock(lines[start], required=False))
            start += 1
            continue
        if len(lines) - start <= 32 - len(blocks) and all(
            line.strip() for line in lines[start:]
        ):
            blocks.extend(ygl.TextBlock(line) for line in lines[start:])
            break
        end = min(start + 51, len(lines))
        # Older Core renderers accept empty table cells but reject an empty
        # TextBlock. Leave a nonblank header for the next run when possible.
        if end < len(lines) and not lines[end].strip():
            for split in range(end - 1, start, -1):
                if lines[split].strip():
                    end = split
                    break
        blocks.append(
            ygl.TableBlock(
                (lines[start],), tuple((line,) for line in lines[start + 1 : end])
            )
        )
        start = end
    return tuple(blocks)


ERRORS = {
    "player_read_unavailable": (ygl.ErrorCode.UNSUPPORTED, "此玩家查询缺少当前账号与用途对应的宿主授权。"),
    "player_exchange_unknown": (ygl.ErrorCode.UPSTREAM_ERROR, "发行方尚未确认这次凭据交换的结果。"),
    "no_match": (ygl.ErrorCode.NOT_FOUND, "未匹配到当前已加载的上游指令。"),
    "account_issuer_unavailable": (
        ygl.ErrorCode.UNSUPPORTED,
        "此账号操作需要受信宿主完成凭据验证，当前未接入。",
    ),
    "missing_port": (ygl.ErrorCode.UNSUPPORTED, "此上游功能需要尚未接入的接口或依赖。"),
    "unsupported_message": (
        ygl.ErrorCode.UNSUPPORTED,
        "此上游回复超出了当前投递能力。",
    ),
    "upstream_error": (ygl.ErrorCode.UPSTREAM_ERROR, "上游处理指令时发生错误。"),
    "timeout": (ygl.ErrorCode.UPSTREAM_ERROR, "上游处理指令超时。"),
}


class Command:
    def __init__(self, module, capability_id, private):
        self.module = module
        self.capability_id = capability_id
        self.private = private

    async def document(self, context, text, parts, privacy):
        if self.capability_id in ("account", FORM_CAPABILITY):
            # Raw account arguments can contain credentials. Asset descriptions
            # and fallbacks only need a stable label for the private response.
            text = "账户操作结果"
        if not isinstance(parts, list) or not 1 <= len(parts) <= 64:
            raise ValueError("invalid message chain")
        if any(isinstance(part, dict) and "poster" in part for part in parts):
            audience = ygl.Privacy.PRIVATE if self.private else ygl.Privacy.PUBLIC
            if (
                privacy is not audience
                or len(parts) != 1
                or parts[0].keys() != {"poster"}
            ):
                raise UnsupportedProjection(
                    "image pages require one supported audience and a single poster"
                )
            poster = parts[0]["poster"]
            if not isinstance(poster, dict) or poster.keys() != {
                "width",
                "height",
                "tiles",
            }:
                raise UnsupportedProjection("invalid image pages")
            width, height, tiles = poster["width"], poster["height"], poster["tiles"]
            if (
                type(width) is not int
                or type(height) is not int
                or not (
                    1 <= width <= 1536
                    and 1 <= height <= 8192
                    and width * height <= 8_000_000
                )
            ):
                raise UnsupportedProjection("invalid image dimensions")
            grid_width = max(400, width)
            columns = max(8, (grid_width + 95) // 96)
            cell_width = (grid_width + columns - 1) // columns
            cell_height = 128
            expected = columns * ((height + cell_height - 1) // cell_height)
            if not isinstance(tiles, list) or len(tiles) != expected or expected > 1000:
                raise UnsupportedProjection("incomplete image")
            items = []
            total = 0
            for i, encoded in enumerate(tiles):
                raw = base64.b64decode(encoded, validate=True)
                total += len(raw)
                if (
                    total > 4 * 1024 * 1024
                    or len(raw) > 1024 * 1024
                    or raw[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
                    or int.from_bytes(raw[16:20], "big") != cell_width
                    or int.from_bytes(raw[20:24], "big") != cell_height
                ):
                    raise UnsupportedProjection("invalid image tile")
                items.append(
                    ygl.cards.DenseCollageItem(
                        str(i + 1), 1, ygl.cards.Asset("png", raw)
                    )
                )
            pages = ygl.cards.DenseCollage(
                tuple(items),
                columns=columns,
                cell_width=cell_width,
                cell_height=cell_height,
                max_height=1024,
                max_pages=8,
                fit="contain",
            )
            card = ygl.cards.Document(
                text,
                (pages,),
                width=columns * cell_width,
                subtitle="同一张原图按从上到下的顺序阅读",
            )
            return ygl.DisplayDocument(
                "Sayu Loader",
                self.module.key,
                text_blocks(["原图未完整显示。"], self.module.key),
                card=card,
                privacy=privacy,
            )
        texts, blocks, images = [], [], []
        for part in parts:
            if isinstance(part, dict) and part.keys() == {"text"}:
                value = part["text"]
                if not isinstance(value, str) or not value.strip():
                    raise ValueError("invalid text")
                texts.append(value)
                blocks.append(ygl.cards.Text(value))
            elif isinstance(part, dict) and part.keys() == {"image"}:
                raw = base64.b64decode(part["image"], validate=True)
                if raw.startswith(b"\xff\xd8\xff"):
                    kind = "jpeg"
                elif raw.startswith(b"\x89PNG\r\n\x1a\n"):
                    kind = "png"
                else:
                    raise UnsupportedProjection("unsupported image format")
                images.append(raw)
                blocks.append(
                    ygl.cards.Image(ygl.cards.Asset(kind, raw, text), height=640)
                )
            else:
                raise ValueError("invalid worker message part")
        card = None
        if images and privacy is ygl.Privacy.PRIVATE:
            if len(parts) != 1 or not images[0].startswith(b"\x89PNG\r\n\x1a\n"):
                raise UnsupportedProjection("owner transport requires a single PNG")
            scope = await self.module.services.scopes.bind(context)
            ref = await scope.resources.store(
                "image/png",
                images[0],
                visibility=ygl.CacheVisibility.USER,
                ttl_seconds=300,
            )
            fallback = (ygl.ImageBlock(ref.asset_id, text, privacy, text, True),)
        elif images:
            if len(images) != 1:
                raise UnsupportedProjection("public projection requires one image")
            fallback = text_blocks([*texts, "图片未显示。"], self.module.key)
            card = ygl.cards.Document(text, tuple(blocks))
        else:
            fallback = text_blocks(texts, self.module.key)
        return ygl.DisplayDocument(
            "Sayu Loader", self.module.key, fallback, card=card, privacy=privacy
        )

    async def invoke(self, context, parameters):
        module = self.module
        # Core can retain the handler while its module is disabled and enabled.
        # Each invocation belongs to the generation active when it enters.
        revision = module.revision
        if module.generation is None:
            raise ygl.ServiceUnavailable()
        privacy = ygl.Privacy.PRIVATE if self.private else ygl.Privacy.PUBLIC
        task = asyncio.current_task()
        module.tasks.add(task)
        error = "upstream_error"
        try:
            text = parameters["text"]
            request = {
                "text": text,
                "capability_id": self.capability_id,
                "event": module.event(context, self.private),
                "private_image": privacy is ygl.Privacy.PRIVATE,
            }
            # Core owns the dispatch deadline, including time spent in the worker queue.
            owner_command = (
                self.private
                and getattr(context, "origin", None) == "command"
                and context.parent_id is None
                and context.capability_id == self.capability_id
                and context.actor_id
                and context.adapter_id
                and context.conversation_id
            )
            if self.capability_id in ("account", FORM_CAPABILITY) and (
                not owner_command
                or request["event"]["conversation_kind"] != "direct"
            ):
                raise ygl.AccessDenied()
            reply = await module.exchange(
                request,
                revision=revision,
                owner_context=context if owner_command else None,
                invocation_context=context,
            )
            if "frames" in reply:
                if reply.keys() != {"frames"} or self.capability_id == FORM_CAPABILITY:
                    raise UnsupportedProjection()
                return ygl.CapabilityResult(
                    "sayu-command",
                    ygl.ResultStatus.SUCCESS,
                    command_reply=command_reply(reply["frames"], context),
                    privacy=privacy,
                )
            if "handled_no_output" in reply:
                status = getattr(ygl.ResultStatus, "HANDLED_NO_OUTPUT", None)
                if (
                    status is None
                    or reply.keys() != {"handled_no_output"}
                    or reply["handled_no_output"] is not True
                    or context.origin != "command"
                    or context.parent_id is not None
                ):
                    raise UnsupportedProjection()
                return ygl.CapabilityResult("sayu-command", status, privacy=privacy)
            if "error" not in reply:
                document = await self.document(
                    context, text, reply["parts"], privacy
                )
                return ygl.CapabilityResult(
                    "sayu-command",
                    ygl.ResultStatus.SUCCESS,
                    document,
                    privacy=privacy,
                )
            error = reply["error"]
        except UnsupportedProjection:
            error = "unsupported_message"
        except (ygl.AccessDenied, ygl.InvalidInvocation):
            raise
        except TimeoutError:
            error = "timeout"
        except (OSError, EOFError, ValueError, TypeError, KeyError):
            pass
        finally:
            module.tasks.discard(task)
        code, message = ERRORS.get(error, ERRORS["upstream_error"])
        return ygl.CapabilityResult(
            "sayu-error",
            ygl.ResultStatus.ERROR,
            error=ygl.ErrorDetail(code, message),
            privacy=privacy,
        )
