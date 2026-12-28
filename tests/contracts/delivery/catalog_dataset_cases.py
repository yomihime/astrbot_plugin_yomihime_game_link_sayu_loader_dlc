"""Replay public dataset callbacks with private synthetic rows or a captured ranking.

For a ranking supply publisher JSON, a list under "rows" of {url, status, content_type,
file, sha256}, and an independent native callback receipt with its PNG beside it.
"""

import asyncio
import base64
import json
import subprocess
import sys
import zlib
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit
from zipfile import ZipFile

from aiohttp import web
from PIL import Image

from contracts.cli import current_command
from contracts.delivery.catalog_contract_peer import peer
from contracts.media.image_contract_fixture import compare_glyphs, compare_pixels
from contracts.support.reference import LEGACY_BLOBS, verify_source
from contracts.support.runtime_fixture import worker_bindings


@dataclass(frozen=True)
class Dataset:
    profile: str
    capability: str
    command: str
    handler: str
    host: str
    path: str
    query: tuple
    header: tuple
    boxes: dict


# Only the data cells are stable. The title can include the current time.
DATASETS = {
    "matrix": Dataset(
        "waves",
        "query",
        "ww矩阵热门队",
        "wutheringwaves_query.handle_matrix_appear_rate",
        "wh.loping151.site",
        "/api/waves/matrix/appear_rate",
        (("char_id", "0"),),
        ("content-type", "application/json"),
        {
            "rate_37_50": (355, 611, 492, 662),
            "score_23456": (355, 998, 492, 1050),
            "team_ids": (40, 775, 515, 808),
        },
    ),
    "rerun": Dataset(
        "genshin",
        "direct",
        "gs复刻列表",
        "genshinuid_returnlist.send_abyss_pic",
        "api.lelaer.com",
        "/ys/getRerunList.php",
        (),
        ("user-agent", "GenshinUID & GsCore"),
        {
            "version": (595, 330, 695, 380),
            "days_137": (101, 950, 241, 1005),
            "weapon": (110, 835, 222, 900),
        },
    ),
}


class DatasetCase:
    def __init__(self, name, status, evidence=None):
        self.evidence = evidence
        self.name, self.status = name, status
        self.images = {}
        self.extra_hosts = ()
        data = DATASETS[name]
        self.profile, self.capability = data.profile, data.capability
        self.commands, self.handler = (data.command,), data.handler
        self.host, self.path, self.header = data.host, data.path, data.header
        self.query = [list(pair) for pair in data.query]

    def prepare(self, resource_root):
        if self.name == "rerun":
            # Supply the same local test artwork to the two real drawing paths.
            folder = resource_root / "GenshinUID/resource/weapon"
            folder.mkdir(parents=True, exist_ok=True)
            Image.new("RGBA", (164, 164), (241, 31, 200, 255)).save(folder / "测试武器.png")

    def peer(self, work):
        return peer(work, host=self.host, extra_hosts=self.extra_hosts, dataset_reply=self.reply)

    def reply(self, request, row):
        key, value = self.header
        row["header_matches"] = request.headers.getall(key, []) == [value]
        if request.path != self.path or row["query"] != self.query or not row["header_matches"]:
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
        boxes = DATASETS[self.name].boxes
        regions = {}
        for label, box in boxes.items():
            assert image.width >= box[2] and image.height >= box[3], (image.size, box)
            region = image.crop(box)
            if label == "weapon":
                assert any(r > 180 and g < 100 and b > 160 for r, g, b in region.getdata())
            else:
                assert len(set(region.getdata())) > 10, (label, image.size)
            if self.evidence is not None:
                self.evidence.mkdir(parents=True, exist_ok=True)
                region.save(self.evidence / f"{self.name}-{label}.png")
            entry = {"pixels_sha256": sha256(region.tobytes()).hexdigest()}
            if label != "weapon":
                ink = region.convert("L").point(lambda v: 255 if v >= 200 else 0, mode="1")
                data = ink.tobytes()
                assert sum(x.bit_count() for x in data) >= 25, (label, "empty text")
                entry["size"] = list(ink.size)
                entry["text_mask"] = base64.b64encode(zlib.compress(data)).decode("ascii")
            regions[label] = entry
        return {
            "width": image.width,
            "height": image.height,
            "business_regions": regions,
        }

    def native_capture(self, original):
        def observe(kind, data):
            if kind == "image" and isinstance(data, str):
                return self.image(base64.b64decode(data.removeprefix("base64://"), validate=True))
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

        stack.enter_context(patch.object(ResourceAccessService, "store", verified_store))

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
        verify_source(native, record["snapshot"], current=False)
        (original,) = native["cases"]
        (actual,) = record["cases"]
        assert actual["input"] == original["input"] == self.commands[0]
        self.check_wire(original["wire"])
        self.check_wire(actual["wire"])
        if self.status == 200:
            assert actual["status"] == "success" and len(actual["parts"]) == 1, actual
            assert len(original["parts"]) == 1 and "business_regions" in original["parts"][0], original
            source, stored = original["parts"][0], actual["parts"][0]
            assert (stored["width"], stored["height"]) == (
                source["width"],
                source["height"],
            )
            assert stored["business_regions"].keys() == source["business_regions"].keys()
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
                        zlib.decompress(base64.b64decode(r["text_mask"], validate=True)),
                    )
                    for r in (left, right)
                ]
                right["native_min_glyph_iou"] = compare_glyphs(*masks, glyphs[label])
            actual["business_result"] = "matches_native_values"
        else:
            assert not any("business_regions" in p for p in (*original["parts"], *actual["parts"]))
            left = "\n".join(p["text"] for p in original["parts"])
            right = "\n".join(p["text"] for p in actual["parts"])
            assert left and right == left, (left, right)
            actual["business_result"] = "upstream_unavailable"


def local_member(root, name):
    if not isinstance(name, str) or Path(name).name != name:
        raise ValueError("invalid capture member")
    path = (root / name).resolve()
    if path.parent != root.resolve():
        raise ValueError("capture member outside corpus")
    return path


class Ranking(DatasetCase):
    def __init__(self, parent, assets, capture, work):
        super().__init__("rerun", 200, work)
        self.commands = ("gs深渊队伍",)
        self.body = parent.read_bytes()
        self.assets = {}
        self.received = work / "received.png"
        original = capture["calls"]
        (index,) = (c for c in original if c["function"] == "public_dataset")
        self.url = index["url"]
        assert self.url == "https://api.lelaer.com/ys/getAbyssRank.php?star=all&role=all"
        assert index["status"] == 200 and sha256(self.body).hexdigest() == index["sha256"]
        for row in json.loads(assets.read_bytes())["rows"]:
            body = local_member(assets.parent, row["file"]).read_bytes()
            assert row["status"] == 200 and sha256(body).hexdigest() == row["sha256"]
            assert row["url"] not in self.assets
            self.assets[row["url"]] = row["content_type"], body
        self.extra_hosts = tuple({urlsplit(url).hostname for url in self.assets})
        self.native_urls = [c["url"] for c in original if c["function"] == "public_avatar"]
        assert self.native_urls and set(self.native_urls) == self.assets.keys()
        for c in original:
            if c["function"] == "public_avatar":
                assert (
                    c["status"] == 200 and c["sha256"] == sha256(self.assets[c["url"]][1]).hexdigest()
                )

    def prepare(self, resource_root):
        assert not resource_root.exists()

    def reply(self, request, row):
        url = str(request.url)
        row["status"] = 200
        if url == self.url:
            assert request.headers.getall("User-Agent") == ["GenshinUID & GsCore"]
            return web.Response(body=self.body, headers={"Content-Type": "text/html;charset=utf-8"})
        mime, image = self.assets[url]
        return web.Response(body=image, headers={"Content-Type": mime})

    def image(self, raw):
        self.received.write_bytes(raw)
        return {"image_sha256": sha256(raw).hexdigest()}


def run_published_dataset_images(parser):
    from contracts.delivery.catalog_delivery_contract import check_core

    if sys.argv[1:2] == ["--pixels"]:
        return compare_pixels(*sys.argv[2:])
    parser.paths("package", "core", "native", "parent", "assets", "output")
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    args.scripts = Path(__file__).resolve().parent
    args.core = args.core.resolve()
    assert sha256(args.package.read_bytes()).hexdigest() == args.sha256
    with ZipFile(args.package) as archive:
        binding = worker_bindings(archive)["genshin"]
    native = json.loads(args.native.read_bytes())
    assert (
        native["snapshot"] == binding[4]
        and native["verified_blobs"] == native["manifest_blobs"] == LEGACY_BLOBS
    )
    source_image = local_member(args.native.parent, native["result"]["file"])
    assert sha256(source_image.read_bytes()).hexdigest() == native["result"]["sha256"]
    with TemporaryDirectory(dir=args.output.resolve().parent) as tmp:
        work = Path(tmp)
        case = Ranking(args.parent, args.assets, native, work)
        record = asyncio.run(check_core(args, work, case))
        (row,) = record["cases"]
        assert row["status"] == "success" and len(row["parts"]) == 1
        wire = row["wire"]
        assert wire[0]["host"] == case.host and len(wire) == len(case.native_urls) + 1
        assert ["https://" + w["host"] + w["path"] for w in wire[1:]] == case.native_urls
        assert all(w["status"] == 200 and not w["credential_header"] for w in wire)
        checked = subprocess.check_output(
            [
                binding[0],
                *current_command(),
                "--pixels",
                source_image,
                case.received,
            ],
            text=True,
            encoding="utf8",
        )
    record["native_sha256"] = sha256(args.native.read_bytes()).hexdigest()
    record["comparison"] = json.loads(checked)
    args.output.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf8")
