"""Synthetic business rows for two original public-source callbacks on loopback TLS."""

import base64
import zlib
from hashlib import sha256
from io import BytesIO
from itertools import groupby
from unittest.mock import patch

from aiohttp import web
from PIL import Image, ImageChops, ImageFilter

from contracts.delivery.catalog_contract_peer import peer


def glyph_masks(region):
    # Isolate consecutive occupied columns; different FreeType builds may
    # place otherwise identical glyphs a few pixels apart along a line.
    columns = range(region.width)
    for occupied, group in groupby(
        columns,
        lambda x: region.crop((x, 0, x + 1, region.height)).getbbox() is not None,
    ):
        positions = list(group)
        if occupied:
            left, right = positions[0], positions[-1] + 1
            yield left, region.crop((left, 0, right, region.height)).convert("L")


def compare_glyphs(left, right, expected_count):
    a, b = list(glyph_masks(left)), list(glyph_masks(right))
    assert len(a) == len(b) == expected_count
    scores = []
    for (x, original), (y, stored) in zip(a, b):
        assert abs(x - y) <= 3 and abs(original.width - stored.width) <= 1
        size = (max(original.width, stored.width) + 4, original.height)
        first = Image.new("L", size)
        first.paste(original, (2, 0))
        best = 0.0
        for shift in (-1, 0, 1):
            other = Image.new("L", size)
            other.paste(stored, (2 + shift, 0))
            if (
                ImageChops.subtract(
                    first, other.filter(ImageFilter.MaxFilter(3))
                ).getbbox()
                or ImageChops.subtract(
                    other, first.filter(ImageFilter.MaxFilter(3))
                ).getbbox()
            ):
                continue
            intersection = ImageChops.darker(first, other).histogram()[255]
            union = ImageChops.lighter(first, other).histogram()[255]
            best = max(best, intersection / union)
        assert best >= 0.95, ("different glyph", len(scores), best)
        scores.append(best)
    return min(scores)


class DatasetCase:
    def __init__(self, name, status, evidence=None):
        self.evidence = evidence
        self.name, self.status = name, status
        self.images = {}
        if name == "matrix":
            self.profile, self.capability = "waves", "query"
            self.commands = ("ww矩阵热门队",)
            self.handler = "wutheringwaves_query.handle_matrix_appear_rate"
            self.host, self.path = "wh.loping151.site", "/api/waves/matrix/appear_rate"
            self.query = [["char_id", "0"]]
            self.header = ("content-type", "application/json")
        else:
            self.profile, self.capability = "genshin", "direct"
            self.commands = ("gs复刻列表",)
            self.handler = "genshinuid_returnlist.send_abyss_pic"
            self.host, self.path = "api.lelaer.com", "/ys/getRerunList.php"
            self.query = []
            self.header = ("user-agent", "GenshinUID & GsCore")

    def prepare(self, resource_root):
        if self.name == "rerun":
            # Supply the same local test artwork to the two real drawing paths.
            folder = resource_root / "GenshinUID/resource/weapon"
            folder.mkdir(parents=True, exist_ok=True)
            Image.new("RGBA", (164, 164), (241, 31, 200, 255)).save(
                folder / "测试武器.png"
            )

    def peer(self, work):
        return peer(work, host=self.host, dataset_reply=self.reply)

    def reply(self, request, row):
        key, value = self.header
        row["header_matches"] = request.headers.getall(key, []) == [value]
        if (
            request.path != self.path
            or row["query"] != self.query
            or not row["header_matches"]
        ):
            raise web.HTTPBadRequest()
        row["status"] = self.status
        if self.status == 503:
            raise web.HTTPServiceUnavailable()
        if self.name == "matrix":
            # Synthetic ids also exercise the original renderer's missing-avatar outline.
            team = {
                "char_ids": [900001, 900002, 900003],
                "rate": 0.375,
                "avg_score": 23456,
            }
            body = {
                "code": 200,
                "data": {k: {"rates": [team]} for k in ("count_top", "score_top")},
            }
        else:
            weapon = {"role": "测试武器", "star": 5, "days": 137, "history": ["4.8上"]}
            body = {"code": 200, "version": "4.8", "result": [[], [], [weapon], []]}
        return web.json_response(body)

    def image(self, raw):
        with Image.open(BytesIO(raw)) as source:
            image = source.convert("RGB")
        if self.name == "matrix":
            # Only the cells are stable. The real title includes the wall-clock time.
            boxes = {
                "rate_37_50": (355, 611, 492, 662),
                "score_23456": (355, 998, 492, 1050),
                "team_ids": (40, 775, 515, 808),
            }
        else:
            boxes = {
                "version": (595, 330, 695, 380),
                "days_137": (101, 950, 241, 1005),
                "weapon": (110, 835, 222, 900),
            }
        regions = {}
        for label, box in boxes.items():
            assert image.width >= box[2] and image.height >= box[3], (image.size, box)
            region = image.crop(box)
            if label == "weapon":
                assert any(
                    r > 180 and g < 100 and b > 160 for r, g, b in region.getdata()
                )
            else:
                assert len(set(region.getdata())) > 10, (label, image.size)
            if self.evidence is not None:
                self.evidence.mkdir(parents=True, exist_ok=True)
                region.save(self.evidence / f"{self.name}-{label}.png")
            entry = {"pixels_sha256": sha256(region.tobytes()).hexdigest()}
            if label != "weapon":
                ink = region.convert("L").point(
                    lambda v: 255 if v >= 200 else 0, mode="1"
                )
                data = ink.tobytes()
                assert sum(x.bit_count() for x in data) >= 25, (label, "empty text")
                entry["size"] = list(ink.size)
                entry["text_mask"] = base64.b64encode(zlib.compress(data)).decode(
                    "ascii"
                )
            regions[label] = entry
        return {
            "width": image.width,
            "height": image.height,
            "business_regions": regions,
        }

    def native_capture(self, original):
        def observe(kind, data):
            if kind == "image" and isinstance(data, str):
                return self.image(
                    base64.b64decode(data.removeprefix("base64://"), validate=True)
                )
            return original(kind, data)

        return observe

    def observe_cache(self, stack):
        from ygl_test_subject.services.resources import ResourceAccessService

        store = ResourceAccessService.store

        async def verified_store(access, media_type, content, **kwargs):
            ref = await store(access, media_type, content, **kwargs)
            if media_type == "image/png":
                data = await access.read(ref.asset_id, visibility=kwargs["visibility"])
                assert data == content
                self.images[ref.asset_id] = self.image(data)
            return ref

        stack.enter_context(
            patch.object(ResourceAccessService, "store", verified_store)
        )

    def document_parts(self, document):
        return [
            self.images[b.asset_id] if b.kind == "image" else {"text": b.text}
            for b in document.ordered_blocks
        ]

    def check_wire(self, wire):
        assert wire == [
            {
                "method": "GET",
                "host": self.host,
                "path": self.path,
                "query": self.query,
                "body_bytes": 0,
                "credential_header": False,
                "status": self.status,
                "header_matches": True,
            }
        ], wire

    def compare(self, record, native):
        from contracts.support.native_contract import REFERENCE_COMMIT

        assert native["reference"] == REFERENCE_COMMIT
        assert native["verified_blobs"] == native["manifest_blobs"] == 1592
        assert native["snapshot"] == record["snapshot"]
        (original,) = native["cases"]
        (actual,) = record["cases"]
        assert actual["input"] == original["input"] == self.commands[0]
        self.check_wire(original["wire"])
        self.check_wire(actual["wire"])
        if self.status == 200:
            assert actual["status"] == "success" and len(actual["parts"]) == 1, actual
            assert (
                len(original["parts"]) == 1
                and "business_regions" in original["parts"][0]
            ), original
            source, stored = original["parts"][0], actual["parts"][0]
            assert (stored["width"], stored["height"]) == (
                source["width"],
                source["height"],
            )
            assert (
                stored["business_regions"].keys() == source["business_regions"].keys()
            )
            for label, left in source["business_regions"].items():
                right = stored["business_regions"][label]
                if "text_mask" not in left:
                    assert right == left, label
                    continue
                if left["pixels_sha256"] == right["pixels_sha256"]:
                    continue
                glyphs = {"rate_37_50": 6, "score_23456": 5, "days_137": 4}
                assert label in glyphs and left["size"] == right["size"], label
                masks = [
                    Image.frombytes(
                        "1",
                        tuple(r["size"]),
                        zlib.decompress(
                            base64.b64decode(r["text_mask"], validate=True)
                        ),
                    )
                    for r in (left, right)
                ]
                right["native_min_glyph_iou"] = compare_glyphs(*masks, glyphs[label])
            actual["business_result"] = "matches_native_values"
        else:
            assert not any(
                "business_regions" in p for p in (*original["parts"], *actual["parts"])
            )
            left = "\n".join(p["text"] for p in original["parts"])
            right = "\n".join(p["text"] for p in actual["parts"])
            assert left and right == left, (left, right)
            actual["business_result"] = "upstream_unavailable"
