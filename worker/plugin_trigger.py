"""Plugin trigger matching on adapter Event objects."""

import re


GAPS = " \t\u3000\u00a0"
RANKS = {
    "fullmatch": 0,
    "command": 1,
    "prefix": 2,
    "suffix": 2,
    "regex": 3,
    "keyword": 4,
    "message": 5,
    "meta": 5,
    "file": 5,
}
_version = 0


def gap_chars():
    return GAPS


def bump_registry_version():
    global _version
    _version += 1


def registry_version():
    return _version


def dispatch_sort_key(trigger, priority):
    length = (
        len(trigger.keyword)
        if trigger.type in {"prefix", "suffix", "command", "fullmatch"}
        else 0
    )
    return (not trigger.prefix, priority, RANKS[trigger.type], -length)


class _Head:
    def __init__(self):
        self.children = {}
        self.routes = []
        self.skip_gap = False


class TriggerIndex:
    """Keep the native candidate order for stable ties in dispatch_sort_key."""

    def __init__(self, routes):
        self.version = registry_version()
        self._owners = {}
        self.heads = _Head()
        self.suffixes = {}
        self.fallback = []
        for route in routes:
            self._owners[route] = route.sv
            head = route.trie_head()
            if (
                route.type in {"command", "fullmatch", "prefix"}
                and head
                and head[0] not in GAPS
            ):
                node = self.heads
                gaps = route.gap_positions()
                for pos, char in enumerate(head, 1):
                    if char not in node.children:
                        node.children[char] = _Head()
                    node = node.children[char]
                    node.skip_gap |= pos in gaps
                node.routes.append(route)
            elif route.type == "suffix" and (ending := route.keyword.rstrip(GAPS)):
                self.suffixes.setdefault(ending[-1], []).append(route)
            else:
                self.fallback.append(route)

    def owner_of(self, trigger):
        return self._owners.get(trigger)

    def candidates(self, ev):
        text = ev.raw_text.strip(GAPS)
        result = []
        if text:
            pending = [(self.heads, 0)]
            while pending:
                node, pos = pending.pop()
                result.extend(node.routes)
                if pos < len(text):
                    if text[pos] in node.children:
                        pending.append((node.children[text[pos]], pos + 1))
                    if node.skip_gap and text[pos] in GAPS:
                        while pos < len(text) and text[pos] in GAPS:
                            pos += 1
                        if pos < len(text) and text[pos] in node.children:
                            pending.append((node.children[text[pos]], pos + 1))
            result.extend(self.suffixes.get(text[-1], ()))
        result.extend(self.fallback)
        return result if ev.is_tome else [route for route in result if not route.to_me]


def install_index(module, routes, active):
    """The public index and dispatcher share one cache per worker generation."""
    from port_errors import Unsupported

    cached = None

    def require_active():
        if not active():
            raise Unsupported("trigger registry has retired")

    class PublicIndex(TriggerIndex):
        def __init__(self):
            require_active()
            super().__init__(routes())

        def candidates(self, ev):
            require_active()
            return super().candidates(ev)

        def owner_of(self, trigger):
            require_active()
            return super().owner_of(trigger)

    def get_trigger_index():
        nonlocal cached
        require_active()
        if cached is None or cached.version != registry_version():
            cached = PublicIndex()
        return cached

    def discard():
        nonlocal cached
        cached = None

    def reset_trigger_index():
        require_active()
        discard()

    PublicIndex.__name__ = PublicIndex.__qualname__ = "TriggerIndex"
    PublicIndex.__module__ = module.__name__
    module.TriggerIndex = PublicIndex
    module.get_trigger_index = get_trigger_index
    module.reset_trigger_index = reset_trigger_index
    return discard


def literal(keyword):
    pieces = []
    previous = ""
    gaps = "[" + GAPS + "]"

    def han(ch):
        return (
            "\u3400" <= ch <= "\u4dbf"
            or "\u4e00" <= ch <= "\u9fff"
            or "\uf900" <= ch <= "\ufaff"
        )

    for char in keyword:
        if char in GAPS:
            if not previous or previous not in GAPS:
                pieces.append(gaps + "+")
        else:
            if (han(previous) and char.isascii() and char.isalnum()) or (
                han(char) and previous.isascii() and previous.isalnum()
            ):
                pieces.append(gaps + "*")
            pieces.append(re.escape(char))
        previous = char
    return "".join(pieces)


class Trigger:
    def __init__(
        self,
        type,
        keyword,
        func,
        prefix="",
        block=False,
        to_me=False,
        aside=None,
        sv=None,
    ):
        self.type, self.keyword, self.func = type, keyword, func
        self.worker_to_ai_meta = None
        self._head = prefix + keyword
        self.prefix, self.block, self.to_me, self._aside, self.sv = (
            prefix,
            block,
            to_me,
            aside,
            sv,
        )
        self._literal = re.compile(literal(keyword))
        self._suffix = re.compile(literal(keyword) + r"\Z")
        self._pattern = None
        if type == "regex":
            try:
                self._pattern = re.compile(keyword)
            except re.error:
                # As in Trigger, a malformed expression fails only when evaluated.
                self._pattern = None
        self._flex_gap = any(
            ch in GAPS for ch in keyword
        ) or self._literal.pattern != re.escape(keyword)

    @property
    def aside(self):
        if self._aside is not None:
            return self._aside
        if self.sv is None:
            return True
        return self.sv.pm > 2 if self.sv.aside is None else self.sv.aside

    @aside.setter
    def aside(self, value):
        self._aside = value

    @property
    def head(self):
        return self._head

    def trie_head(self):
        return self.head

    def gap_positions(self):
        if self._flex_gap and self.head:
            return frozenset(range(len(self.head) + 1))
        return frozenset([len(self.prefix)]) if self.prefix else frozenset()

    def _after_prefix(self, msg):
        text = msg.strip(GAPS)
        return (
            text[len(self.prefix) :].lstrip(GAPS)
            if text.startswith(self.prefix)
            else None
        )

    def check_command(self, ev):
        if self.to_me and not ev.is_tome:
            return False
        mode = self.type
        if mode == "message":
            return True
        if mode == "meta":
            return ev.meta_event_type == self.keyword
        if mode == "file":
            return bool(
                ev.file and ev.file_name and ev.file_name.split(".")[-1] == self.keyword
            )
        raw = ev.raw_text
        if mode == "command" and raw.startswith(self.head):
            return True
        if mode == "fullmatch" and raw == self.head:
            return True
        if mode == "prefix" and raw.startswith(self.head):
            return bool(raw[len(self.head) :].lstrip(GAPS))
        if (
            mode == "suffix"
            and raw.startswith(self.prefix)
            and raw.endswith(self.keyword)
            and raw != self.head
        ):
            return True
        body = self._after_prefix(raw)
        if body is None:
            return False
        if mode == "keyword":
            return self.keyword in raw.strip(GAPS)
        if mode == "regex":
            return bool(re.findall(self._pattern or self.keyword, body))
        if mode == "suffix":
            if not self.prefix and not self._flex_gap and raw[:1] not in GAPS:
                return False
            return bool(self._suffix.search(body) and not self._literal.fullmatch(body))
        if mode not in {"fullmatch", "command", "prefix"}:
            return False
        if not self.prefix and not self._flex_gap and raw and raw[0] not in GAPS:
            if mode == "fullmatch":
                return raw == self.head
            if mode == "command":
                return raw.startswith(self.head)
        match = self._literal.match(body)
        if match is None:
            return False
        tail = body[match.end() :]
        if mode == "fullmatch":
            return not tail
        return bool(tail) if mode == "prefix" else True

    async def get_command(self, msg):
        body = self._after_prefix(msg.raw_text)
        if body is None:
            body = msg.raw_text
        if self.type == "regex":
            match = re.search(self.keyword, body)
            if match:
                msg.regex_group = match.groups()
                msg.regex_dict = match.groupdict()
                msg.command = "|".join(part or "" for part in msg.regex_group)
            msg.text = "|".join(
                part or "" for part in re.split(self.keyword, msg.raw_text)
            )
        else:
            msg.command = self.keyword
            match = self._literal.match(body)
            msg.text = (
                body[match.end() :] if match else body.replace(self.keyword, "", 1)
            ).strip(GAPS)
        return msg
