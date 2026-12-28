"""Image settings and observations for isolated native/Loader comparisons."""

import hashlib
from io import BytesIO
import json


def set_image_quality(resources, quality):
    configs = resources / "configs"
    configs.mkdir(parents=True, exist_ok=True)
    (configs / "pic_gen_config.json").write_text(json.dumps({
        "PicQuality": {"type": "GsIntConfig", "title": "Quality", "desc": "", "data": quality}
    }), encoding="utf8")


def pixel_signature(data):
    from PIL import Image

    with Image.open(BytesIO(data)) as image, image.convert("RGB") as rgb:
        return {"size": list(rgb.size), "rgb_sha256": hashlib.sha256(rgb.tobytes()).hexdigest()}
