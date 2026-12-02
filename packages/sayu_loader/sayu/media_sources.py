"""Pinned public document and attachment declarations shared by the module and worker."""

from dataclasses import dataclass
from hashlib import sha256
import re


@dataclass(frozen=True)
class LinkedMedia:
    route: str
    parent_source: str
    parent_host: str
    parent_path: str
    media_source: str
    media_host: str
    formats: tuple[tuple[str, re.Pattern], ...]
    field_path: tuple[str | int, ...]
    dataset: str | None = None

    def url(self):
        return f"https://{self.parent_host}{self.parent_path}"

    def media_type(self, path):
        return next(
            (mime for mime, pattern in self.formats if pattern.fullmatch(path)), None
        )

    def children(self, doc):
        prefix = f"https://{self.media_host}"
        if not isinstance(doc, dict) or len(doc) > 256:
            raise ValueError("invalid publisher index")

        def values(node, steps):
            if not steps:
                yield node
                return
            key, *tail = steps
            if key == "*":
                if isinstance(node, list):
                    for row in node:
                        yield from values(row, tail)
            elif type(key) is int and isinstance(node, list) and key < len(node):
                yield from values(node[key], tail)
            elif isinstance(node, dict) and key in node:
                yield from values(node[key], tail)

        roots = (doc,) if self.dataset else doc.values()
        for root in roots:
            for value in values(root, self.field_path):
                if isinstance(value, str) and value.startswith(prefix):
                    path = value[len(prefix) :]
                    if self.media_type(path):
                        yield value, path


_ANNOUNCEMENT = r"/upload/ann/20[0-9]{2}/(?:0[1-9]|1[0-2])/(?:0[1-9]|[12][0-9]|3[01])/[a-f0-9]{32}_[0-9]{1,24}"

PUBLISHED_MEDIA = (
    LinkedMedia(
        "sayugs",
        "sayu_ambr_static",
        "gi.yatta.moe",
        "/assets/data/event.json",
        "sayu_ann_media",
        "sdk.hoyoverse.com",
        (
            ("image/png", re.compile(_ANNOUNCEMENT + r"_transformed\.png", re.ASCII)),
            (
                "image/jpeg",
                re.compile(_ANNOUNCEMENT + r"(?:_transformed)?\.jpg", re.ASCII),
            ),
        ),
        ("banner", "CHS"),
    ),
    # The two extensionless CDN layouts do not identify a representation.
    # Only image/png with a valid PNG body is admitted for these avatar fields.
    *(
        LinkedMedia(
            "sayugs",
            "sayu_teyvat",
            "api.lelaer.com",
            "/ys/getAbyssRank.php",
            source,
            host,
            (("image/png", re.compile(pattern, re.ASCII)),),
            ("result", 3, "*", "role", "*", "avatar"),
            dataset="abyss",
        )
        for source, host, pattern in (
            ("sayu_inews_avatar", "inews.gtimg.com", r"/om_bt/[a-zA-Z0-9_-]{1,128}/0"),
            (
                "sayu_bbs_avatar",
                "upload-bbs.mihoyo.com",
                r"/game_record/genshin/character_icon/UI_AvatarIcon_[a-zA-Z0-9_]{1,64}\.png",
            ),
            ("sayu_qpic_avatar", "shp.qpic.cn", r"/cfwebcap/0/[0-9a-f]{1,128}/0"),
        )
    ),
)


def attachment_key(nonce, parent_digest, url):
    return sha256(f"{nonce}\0{parent_digest}\0{url}".encode("ascii")).hexdigest()
