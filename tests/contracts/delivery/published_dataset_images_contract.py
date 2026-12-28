"""Replay an archived public abyss ranking and its images through Core on loopback.

Supply the publisher JSON, a JSON list under "rows" of {url, status, content_type,
file, sha256}, and an independent native callback receipt with its PNG beside it.
The receipt records public_dataset/public_avatar calls, their URLs and byte digests.
"""

import argparse
import ast
import asyncio
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from zipfile import ZipFile

from aiohttp import web
from PIL import Image, ImageChops

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

def compare_pixels(native, delivered):
    # Run with the profile's pinned Pillow build. The original renderer fixes
    # these cell positions before the owner projection resizes the entire image.
    with Image.open(native) as source, Image.open(delivered) as output:
        assert source.format == output.format == "PNG" and source.size == (1500, 3460)
        scale = ((128 * 1024 * 1024 // 36) / (source.width * source.height)) ** 0.5
        assert output.size == tuple(int(n * scale) for n in source.size)
        projected = source.convert("RGB").resize(output.size, Image.Resampling.LANCZOS)
        diff = ImageChops.difference(projected, output.convert("RGB"))
        x, y = output.width / source.width, output.height / source.height
        portraits = [
            (64 + c * 150, 620 + i * 190, 178 + c * 150, 750 + i * 190)
            for i in range(14)
            for c in range(4)
        ]
        statistics = [(718, 638 + i * 190, 1410, 740 + i * 190) for i in range(14)]
        for a, b, c, d in portraits + statistics:
            assert (
                diff.crop(
                    (round(a * x), round(b * y), round(c * x), round(d * y))
                ).getbbox()
                is None
            )
        print(
            json.dumps(
                {
                    "portraits": len(portraits),
                    "statistics_rows": len(statistics),
                    "size": output.size,
                    "whole_image_equal": diff.getbbox() is None,
                }
            )
        )


if __name__ == "__main__" and sys.argv[1:2] == ["--pixels"]:
    compare_pixels(*sys.argv[2:])
    sys.exit(0)


from contracts.delivery.catalog_contract_peer import peer  # noqa: E402
from contracts.delivery.catalog_dataset_cases import DatasetCase  # noqa: E402
from contracts.delivery.catalog_delivery_contract import check_core  # noqa: E402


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
        assert (
            self.url == "https://api.lelaer.com/ys/getAbyssRank.php?star=all&role=all"
        )
        assert (
            index["status"] == 200 and sha256(self.body).hexdigest() == index["sha256"]
        )
        for row in json.loads(assets.read_bytes())["rows"]:
            body = local_member(assets.parent, row["file"]).read_bytes()
            assert row["status"] == 200 and sha256(body).hexdigest() == row["sha256"]
            assert row["url"] not in self.assets
            self.assets[row["url"]] = row["content_type"], body
        self.native_urls = [
            c["url"] for c in original if c["function"] == "public_avatar"
        ]
        assert self.native_urls and set(self.native_urls) == self.assets.keys()
        for c in original:
            if c["function"] == "public_avatar":
                assert (
                    c["status"] == 200
                    and c["sha256"] == sha256(self.assets[c["url"]][1]).hexdigest()
                )

    def prepare(self, resource_root):
        assert not resource_root.exists()

    def peer(self, work):
        hosts = {urlsplit(url).hostname for url in self.assets}
        return peer(
            work, host=self.host, extra_hosts=tuple(hosts), dataset_reply=self.reply
        )

    def reply(self, request, row):
        url = str(request.url)
        row["status"] = 200
        if url == self.url:
            assert request.headers.getall("User-Agent") == ["GenshinUID & GsCore"]
            return web.Response(
                body=self.body, headers={"Content-Type": "text/html;charset=utf-8"}
            )
        mime, image = self.assets[url]
        return web.Response(body=image, headers={"Content-Type": mime})

    def image(self, raw):
        self.received.write_bytes(raw)
        return {"image_sha256": sha256(raw).hexdigest()}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    for key in ("package", "core", "native", "parent", "assets", "output"):
        cli.add_argument("--" + key, type=Path, required=True)
    cli.add_argument("--sha256", required=True)
    args = cli.parse_args()
    args.scripts = Path(__file__).resolve().parent
    args.core = args.core.resolve()
    assert sha256(args.package.read_bytes()).hexdigest() == args.sha256
    with ZipFile(args.package) as archive:
        tree = ast.parse(archive.read("packages/sayu_loader/sayu/runtime.py"))
        binding = ast.literal_eval(tree.body[0].value)["genshin"]
    native = json.loads(args.native.read_bytes())
    assert (
        native["snapshot"] == binding[4]
        and native["verified_blobs"] == native["manifest_blobs"] == 1592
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
        assert [
            "https://" + w["host"] + w["path"] for w in wire[1:]
        ] == case.native_urls
        assert all(w["status"] == 200 and not w["credential_header"] for w in wire)
        checked = subprocess.check_output(
            [
                binding[0],
                "-IB",
                "-X",
                "utf8",
                __file__,
                "--pixels",
                source_image,
                case.received,
            ],
            text=True,
            encoding="utf8",
        )
    record["native_sha256"] = sha256(args.native.read_bytes()).hexdigest()
    record["comparison"] = json.loads(checked)
    args.output.write_text(
        json.dumps(record, ensure_ascii=False, indent=2), encoding="utf8"
    )


if __name__ == "__main__":
    main()
