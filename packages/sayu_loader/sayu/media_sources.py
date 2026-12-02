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
    field_path: tuple[str, ...]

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
        for row in doc.values():
            value = row
            for key in self.field_path:
                value = value.get(key) if isinstance(value, dict) else None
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
)


def attachment_key(nonce, parent_digest, url):
    return sha256(f"{nonce}\0{parent_digest}\0{url}".encode("ascii")).hexdigest()
