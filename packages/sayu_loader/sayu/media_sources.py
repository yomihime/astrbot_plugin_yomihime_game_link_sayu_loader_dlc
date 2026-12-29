"""Pinned public document and attachment declarations shared by the module and worker."""

from dataclasses import dataclass
from hashlib import sha256
from html.parser import HTMLParser
import re


class _ImageSources(HTMLParser):
    """Extract only literal img[src] values; never resolve or open a URL."""

    def __init__(self):
        super().__init__()
        self.urls = []

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            sources = [value for key, value in attrs if key == "src"]
            if len(sources) == 1:
                self.urls.append(sources[0])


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
    html_field_path: tuple[str | int, ...] = ()
    success_code: tuple[str, int] | None = None
    parent_mimes: tuple[str, ...] = ("application/json",)
    upstream_caches_document: bool = False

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
        if self.success_code:
            key, expected = self.success_code
            if type(doc.get(key)) is not int or doc[key] != expected:
                return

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
        def image_values(root):
            yield from values(root, self.field_path)
            if self.html_field_path:
                for field in values(root, self.html_field_path):
                    if not isinstance(field, str) or len(field) > 64 * 1024:
                        continue
                    parser = _ImageSources()
                    try:
                        parser.feed(field)
                        parser.close()
                    except (AssertionError, ValueError):
                        # Malformed markup cannot authorize a partial result.
                        continue
                    yield from parser.urls

        for root in roots:
            for value in image_values(root):
                if isinstance(value, str) and value.startswith(prefix):
                    path = value[len(prefix) :]
                    if self.media_type(path):
                        yield value, path


_ANNOUNCEMENT = r"/upload/ann/20[0-9]{2}/(?:0[1-9]|1[0-2])/(?:0[1-9]|[12][0-9]|3[01])/[a-f0-9]{32}_[0-9]{1,24}"
_ANN_FORMATS = (
    ("image/png", re.compile(_ANNOUNCEMENT + r"_transformed\.png", re.ASCII)),
    ("image/jpeg", re.compile(_ANNOUNCEMENT + r"(?:_transformed)?\.jpg", re.ASCII)),
)

PUBLISHED_MEDIA = (
    LinkedMedia(
        "sayugs",
        "sayu_ambr_static",
        "gi.yatta.moe",
        "/assets/data/event.json",
        "sayu_ann_media",
        "sdk.hoyoverse.com",
        _ANN_FORMATS,
        ("banner", "CHS"),
    ),
    LinkedMedia(
        "sayugs",
        "sayu_ann_list",
        "hk4e-api-static.mihoyo.com",
        "/common/hk4e_cn/announcement/api/getAnnContent",
        "sayu_ann_cn_media",
        "sdk-webstatic.mihoyo.com",
        _ANN_FORMATS,
        ("data", "list", "*", "banner"),
        dataset="announcement_content",
        html_field_path=("data", "list", "*", "content"),
        success_code=("retcode", 0),
        upstream_caches_document=True,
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
            parent_mimes=("application/json", "text/html"),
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
