"""Public segment conversions and per-worker template resources.

Derived from gsuid_core 96cd7353, GPL-3.0. See licenses/gsuid_core-COPYING.txt.
Conversion is separate from permission to send a segment on an adapter.
"""

from collections.abc import MutableMapping, MutableSet
from copy import deepcopy
from functools import wraps
import json
from pathlib import Path
import re
from typing import Dict, List, Optional, Tuple, TypedDict, Union

from plugin_data_store import storage_lifetime
from plugin_messages import Button, ButtonList, Message
from port_errors import Unsupported
from sayu_api.segments import _decode_inline


class MarkdownTemplates(TypedDict):
    template_id: str
    para: list[str]


def template_button_to_buttons(button_data):
    def decode(item):
        render = item["render_data"]
        return Button(render["label"], item["action"]["data"], render["visited_label"])

    return [[decode(item) for item in row["buttons"]] for row in button_data["rows"]]


def parse_button(buttons):
    result = []
    for item in buttons:
        if isinstance(item, Button):
            result.append(item)
        elif isinstance(item, list):
            result.extend(item)
    return result


def _template_pattern(content):
    fields = re.findall(r"{{([^\n{}]+)}}", content)
    text = re.sub(r"{{([^\n{}]+)}}", "$$", content.strip())
    for char in "()[]":
        text = text.replace(char, "\\" + char)
    text = text.replace("\n!", r")?\r?\!?(").replace("\n", r")?\r?(")
    for name in fields:
        text = text.replace("$$", rf"(?P<{name.replace('.', '')}>[\s\S]+)", 1)
    return "(" + text + ")?", [name[1:] for name in fields]


def _load_templates(module, resource):
    def files(folder):
        # These are local plugin resources, never URLs or external adapter paths.
        directory = Path(folder)
        for item in directory.iterdir():
            if not item.resolve().is_relative_to(directory.resolve()):
                raise Unsupported("template outside the plugin template directory")
            yield item, item.read_text(encoding="utf8")

    module.template_button_to_buttons = template_button_to_buttons
    module.parse_button = parse_button
    module.MarkdownTemplates = MarkdownTemplates
    module.buttons_template_path = resource(["template", "buttons"])
    module.markdown_template_path = resource(["template", "markdown"])
    module.custom_buttons_template = resource(["template", "custom_buttons"])
    module.button_templates = {
        path.stem: template_button_to_buttons(json.loads(text))
        for path, text in files(module.buttons_template_path)
    }
    module.custom_buttons = {}
    for path, text in files(module.custom_buttons_template):
        data = json.loads(text)
        if data.get("id"):
            module.custom_buttons[path.stem] = Message("template_buttons", data["id"])
        elif data.get("custom_button"):
            module.custom_buttons[path.stem] = Message("buttons", data["custom_button"])

    default, scoped = {}, {}
    for path, text in files(module.markdown_template_path):
        name = path.stem
        target = default
        if name.count("_") >= 2:
            bot, name = name.split("_", 1)
            target = scoped.setdefault(bot, {})
        pattern, fields = _template_pattern(text)
        target[pattern] = {"template_id": name, "para": fields}

    def ordered(items):
        return {key: items[key] for key in sorted(items, key=len, reverse=True)}

    module.markdown_templates = ordered(default)
    module.markdown_templates_by_bot = {
        bot: ordered(items) for bot, items in scoped.items()
    }


class PlatformVal(TypedDict):
    receive: int
    send: int
    command: int
    image: int
    user_count: int
    group_count: int
    group: Dict[str, Dict[str, int]]
    user: Dict[str, Dict[str, int]]


def _merge_counts(left, right):
    counts = {key: dict(commands) for key, commands in left.items()}
    for key, commands in right.items():
        target = counts.setdefault(key, {})
        for name, value in commands.items():
            target[name] = target.get(name, 0) + value
    return counts


def merge_dict(dict1: PlatformVal, dict2: PlatformVal) -> PlatformVal:
    return PlatformVal(
        receive=dict1["receive"] + dict2["receive"],
        send=dict1["send"] + dict2["send"],
        command=dict1["command"] + dict2["command"],
        image=dict1["image"] + dict2["image"],
        user_count=dict1["user_count"] + dict2["user_count"],
        group_count=dict1["group_count"] + dict2["group_count"],
        group=_merge_counts(dict1["group"], dict2["group"]),
        user=_merge_counts(dict1["user"], dict2["user"]),
    )


class _TrafficView:
    """Resolve imported counters in the current history partition on each operation."""

    def __init__(self, module, name):
        self.module = module
        self.name = name
        self.unbound = {}

    def _current(self):
        store = self.module._history
        if store is None:
            return self.unbound
        return getattr(store.statistics(), self.name)

    def __iter__(self):
        return iter(self._current())

    def __len__(self):
        return len(self._current())

    def copy(self):
        return self._current().copy()

    def __deepcopy__(self, memo):
        return deepcopy(self._current(), memo)


class _TrafficMap(_TrafficView, MutableMapping):
    def __getitem__(self, key):
        return self._current()[key]

    def __setitem__(self, key, value):
        self._current()[key] = value

    def __delitem__(self, key):
        del self._current()[key]


class _TrafficSet(_TrafficView, MutableSet):
    _from_iterable = staticmethod(set)

    def __contains__(self, item):
        return item in self._current()

    def add(self, item):
        self._current().add(item)

    def discard(self, item):
        self._current().discard(item)


def _install_counts(module):
    module.PlatformVal = PlatformVal
    module.GlobalVal = Dict[str, PlatformVal]
    module.BotVal = Dict[str, module.GlobalVal]
    module.BotKey = Tuple[str, str]
    module.platform_val = dict(
        receive=0,
        send=0,
        command=0,
        image=0,
        user_count=0,
        group_count=0,
        group={},
        user={},
    )
    module._history = None
    module.bot_val = _TrafficMap(module, "bot_val")
    module.bot_dirty = _TrafficMap(module, "bot_dirty")

    def mark_command_dirty(bot_id, bot_self_id, data_type, target_id, command_name):
        keys = module.bot_dirty.setdefault(bot_id, {}).setdefault(bot_self_id, set())
        keys.add((data_type, target_id, command_name))

    def clear_runtime_global_val():
        if module._history is not None:
            return module._history.statistics().clear_runtime_global_val()
        module.bot_val.clear()
        module.bot_dirty.clear()

    def get_platform_val(bot_id, bot_self_id):
        if bot_id is None or bot_self_id is None:
            result = deepcopy(module.platform_val)
            for instances in module.bot_val.values():
                for counters in instances.values():
                    result = merge_dict(counters, result)
            return result
        bots = module.bot_val.setdefault(bot_id, {})
        if bot_self_id not in bots:
            bots[bot_self_id] = deepcopy(module.platform_val)
        return bots[bot_self_id]

    async def get_global_val(bot_id, bot_self_id, day=None):
        if day or bot_id is None or bot_self_id is None:
            if module._history is not None:
                return await module._history.statistics().get_global_val(bot_id, bot_self_id, day)
            raise Unsupported(
                "historical and database-wide traffic require host statistics"
            )
        return get_platform_val(bot_id, bot_self_id)

    module.merge_dict = merge_dict
    module.get_global_val = get_global_val
    module.get_platform_val = get_platform_val
    module.mark_command_dirty = mark_command_dirty
    module.clear_runtime_global_val = clear_runtime_global_val


async def check_same_buttons(a: List[Button], b: List[Button]) -> bool:
    # Native membership comparison deliberately does not consume duplicate matches.
    return len(a) == len(b) and all(button in b for button in a)


class _UnavailablePublisher:
    async def upload(self, file_name, files):
        raise Unsupported("image upload requires a host image service")

    async def delete(self, *args, **kwargs):
        raise Unsupported("image deletion requires a host image service")


async def _image_to_local_url(image: Union[bytes, str]) -> List[Message]:
    if isinstance(image, str) and not image.startswith("base64://"):
        return [Message("image", image.replace("link://", ""))]
    raise Unsupported("serving local images requires a host image service")


async def _image_to_remote_url(image: Union[bytes, str]) -> List[Message]:
    raise Unsupported("publishing images requires a host image service")


async def _image_to_url(image: Union[str, bytes], send_type: str, message: Message):
    from gsuid_core import segment

    if send_type == "link_remote":
        return await _image_to_remote_url(image)
    if send_type == "link_local" or (segment.IS_UPLOAD and segment.SERVER == "local"):
        return await _image_to_local_url(image)
    if segment.IS_UPLOAD or segment.pclient is not None:
        return await _image_to_remote_url(image)
    return [message]


async def _linked_image(segment, url):
    from linked_media_reader import attachment
    from sayu_compat import MAX_INPUT_IMAGE_BYTES

    # A publisher attachment can expire or be revoked independently of a
    # worker. Only immutable, explicitly declared static URLs are shareable.
    public = url in segment._published_urls and attachment(url) is None
    cache = segment.URL_MAP
    if public and url in cache:
        return Message("image", cache[url])
    response = await segment.sget(url)
    image = segment.MessageSegment.image(response.content)
    if public:
        cache[url] = image.data
        while (
            len(cache) > 32 or sum(map(len, cache.values())) > 2 * MAX_INPUT_IMAGE_BYTES
        ):
            del cache[next(iter(cache))]
    return image


async def _convert_image(message, bot_id, bot_self_id):
    from gsuid_core import segment

    if message.data is None:
        return []
    mode = segment.send_pic_config.get_config(bot_id, "base64").data
    if message.type == "text" and segment.is_text2pic:
        from gsuid_core.utils.image.convert import text2pic

        message = Message("image", await text2pic(message.data))
    if message.type != "image":
        return [message]
    counters = await segment.get_global_val(bot_id, bot_self_id)
    counters["image"] += 1
    data = message.data
    if isinstance(data, str) and data.startswith("file://"):
        return [message]
    if isinstance(data, str) and data.startswith("link://"):
        if mode != "base64":
            return [Message("image", data)]
        return [await _linked_image(segment, data.removeprefix("link://"))]
    if isinstance(data, str) and data.startswith("base64://"):
        raw = _decode_inline(data)
        if mode == "base64":
            return [Message("image", data)]
        data = raw
    elif not isinstance(data, bytes):
        raise AssertionError
    elif mode == "base64":
        return [segment.MessageSegment.image(data)]
    return await _image_to_url(data, mode, message)


async def _convert_message(message, bot_id, bot_self_id):
    from gsuid_core.segment import MessageSegment

    if isinstance(message, Message):
        if message.data is None:
            return [message]
        if message.type == "node":
            parts = []
            for part in message.data:
                if part.type == "image":
                    parts.extend(await _convert_image(part, bot_id, bot_self_id))
                else:
                    parts.append(part)
            return [MessageSegment.node(parts)]
        if message.type != "image":
            return [message]
    elif isinstance(message, str):
        kind = "image" if message.startswith(("base64://", "file://")) else "text"
        message = Message(kind, message)
    elif isinstance(message, (bytes, bytearray, memoryview)):
        message = Message("image", bytes(message))
    else:
        return [message]
    return await _convert_image(message, bot_id, bot_self_id)


async def convert_message(
    message: Union[Message, List[Message], List[str], str, bytes],
    bot_id: str,
    bot_self_id: str,
) -> List[Message]:
    from gsuid_core.segment import MessageSegment

    if not isinstance(message, list):
        return await _convert_message(message, bot_id, bot_self_id)
    if all(isinstance(item, str) for item in message):
        return [MessageSegment.node(message)]
    parts = []
    for item in message:
        parts.extend(await _convert_message(item, bot_id, bot_self_id))
    return parts


async def markdown_to_template_markdown(
    message: List[Message], bot_self_id: Optional[str] = None
) -> List[Message]:
    from gsuid_core import segment

    scoped = segment.markdown_templates_by_bot
    rules = (
        scoped.get(bot_self_id, {})
        if bot_self_id and scoped
        else segment.markdown_templates
    )
    result = []
    for part in message:
        best = None
        if part.type == "markdown":
            for pattern, rule in rules.items():
                match = re.fullmatch(pattern, str(part.data).strip())
                if match:
                    groups = match.groupdict()
                    score = sum(value is not None for value in groups.values())
                    if best is None or score >= best[0]:
                        best = score, rule["template_id"], groups
        if best is None:
            result.append(part)
        else:
            values = {
                key: value.replace("\n", "\r") if segment.is_lf else value
                for key, value in best[2].items()
                if value
            }
            result.extend(segment.MessageSegment.template_markdown(best[1], values))
    return result


def _sizes(message):
    index = None
    images, sizes, pairs = [], [], {}
    for i, part in enumerate(message):
        if part.type == "image":
            index = i
            images.append(i)
        elif part.type == "image_size":
            size = part.data
            if (
                isinstance(size, (tuple, list))
                and len(size) == 2
                and all(isinstance(x, int) for x in size)
            ):
                sizes.append(tuple(size))
                if index is not None:
                    pairs[index] = sizes[-1]
                    index = None
    if len(images) == len(sizes) == 1:
        pairs[images[0]] = sizes[0]
    return pairs


async def to_markdown(
    message: List[Message],
    buttons: Optional[Union[List[Button], List[List[Button]]]] = None,
    bot_id: str = "onebot",
) -> List[Message]:
    from gsuid_core import segment

    mode = segment.send_pic_config.get_config(bot_id, "base64").data
    if buttons is None and not segment.force_send_md:
        return message
    sizes = _sizes(message)
    parts, lines = [], []
    for i, part in enumerate(message):
        data = part.data
        if part.type == "text":
            if not isinstance(data, str):
                raise AssertionError
            lines.append(data.replace("\n", "\r\r" if segment.is_lf else "\n\n"))
        elif part.type == "image":
            if not isinstance(data, str):
                continue
            if data.startswith("file://"):
                parts.append(part)
                continue
            if data.startswith("link://"):
                url = data.replace("link://", "")
            elif data.startswith("base64://"):
                url = await _image_to_url(data, mode, part)
            else:
                continue
            if url and i in sizes:
                width, height = sizes[i]
                lines.append(f"![图片 #{width}px #{height}px]({url})")
        else:
            parts.append(part)
    markdown = segment.MessageSegment.markdown
    if segment.is_split_button:
        return parts + markdown("\n".join(lines)) + markdown(" ", buttons)
    return parts + markdown("\n".join(lines), buttons)


def install_segments(package, segment, resource):
    from gsuid_core.utils.plugins_config.gs_config import (
        bm_config,
        pic_upload_config,
        send_pic_config,
    )

    templates = package("gsuid_core.load_template")
    _load_templates(templates, resource)
    counts = package("gsuid_core.global_val")
    counts.get_res_path = resource
    counts.global_val_path = resource(["GsCore", "global"])
    _install_counts(counts)
    segment.markdown_templates = templates.markdown_templates
    segment.markdown_templates_by_bot = templates.markdown_templates_by_bot
    segment.is_text2pic = False
    segment.force_send_md = bm_config.get_config("ForceSendMD").data
    segment.is_lf = bm_config.get_config("UseCRLFReplaceLFForMD").data
    segment.is_split_button = bm_config.get_config("SplitMDAndButtons").data
    segment.send_pic_config = send_pic_config
    segment.pic_upload_config = pic_upload_config
    segment.pic_srv = pic_upload_config.get_config("PicSrv").data
    segment.SERVER = pic_upload_config.get_config("PicUploader").data
    segment.IS_UPLOAD = pic_upload_config.get_config("EnablePicSrv").data
    segment.pclient = (
        _UnavailablePublisher()
        if segment.IS_UPLOAD and segment.SERVER in {"smms", "custom", "s3"}
        else None
    )
    segment.URL_MAP = {}
    segment._published_urls = frozenset()
    segment.Message = Message
    segment.Button = Button
    segment.ButtonList = ButtonList
    segment.get_global_val = counts.get_global_val
    check = storage_lifetime()

    def active(method):
        @wraps(method)
        async def call(*args, **kwargs):
            check()
            return await method(*args, **kwargs)

        return call

    segment._image_to_local_url = active(_image_to_local_url)
    segment._image_to_remote_url = active(_image_to_remote_url)
    segment._image_to_url = active(_image_to_url)
    segment._convert_message_to_image = active(_convert_image)
    segment._convert_message = active(_convert_message)
    segment.convert_message = active(convert_message)
    segment.markdown_to_template_markdown = active(markdown_to_template_markdown)
    segment.to_markdown = active(to_markdown)
    segment.check_same_buttons = check_same_buttons
