"""Build-only input for gsuid_core image_tools, pinned to native commit and bytes."""

from hashlib import sha256
from pathlib import Path
from urllib.request import urlopen

COMMIT = "96cd7353be3100ff982bccc33e554961837c778e"
BASE = f"https://raw.githubusercontent.com/Genshin-bots/gsuid_core/{COMMIT}/"
TEXTURES = "gsuid_core/utils/image/texture2d/"
CARD = "gsuid_core/buildin_plugins/core_command/core_user/texture2d/"
ASSETS = {
    CARD + "bar.png": "fe0771dbfbce63cd504126354bbfc8ef8b3b1b52ff601f11f8e48edccddc23bb",
    CARD + "status.png": "84ce13076c8174f3af5e2852b0b56843bd2cd84f0e49d464c2c9b5b3c7484c34",
    CARD + "status_off.png": "4b2ecc0a23f8b203ae900b64d08a65c691e9d8b9bb95bbab1dff432710310cb2",
    CARD + "status_on.png": "0708a8be926e731da60d01a0908a29bb09f09cd250e719962a303ac095dadcaa",
    CARD + "user_title.png": "7f9c739e45bf8ff5929b8dfa96f17314e19b19336b742740b59c1c219ca1ef92",
    "gsuid_core/utils/cookie_manager/pic/ck_fg.png": "10f9f12533640bea66db95794bdeb46fa8379d78492a3b596f7ef594cca88ed4",
    TEXTURES + "footer.png": "57e7c9c6e56750abb258dad6c29b5932a2f56f9774bb53879db948d8efe5f95e",
    TEXTURES + "yes.png": "6f1bc9e56b254a4f3cd1b6184feb873f5a5612cae0e104d273d0936e56f28553",
    TEXTURES + "no.png": "c958c9a67428a73d8b9490f5e0a698d9db8c1896079cdb5a535585d571ed4b98",
    TEXTURES + "div.png": "82d81f2c96c538f72316179d5f1573214add4055e3924661612958a7b7ed89f9",
    TEXTURES + "error_img.png": "cb8eca2fcb2c84b966886f0335d3b279dea6b08798ad95335683920860ab2f89",
    "gsuid_core/utils/default_bg/bg.jpg": "2ed64b8ff94ccd5f2ce159cf2ae1cdde2621892ddf0895f29149398aec2558fa",
    TEXTURES
    + "bg_mask.png": "ce3cc2d647a28fa8aa321dbbc196891f5daabb47deb77beb8f1394c8254bd286",
    TEXTURES
    + "icon.jpg": "6adf4b87363e162338bf27421bf037809386e957fbf0e5a9de9d73f0c50ef8f2",
    TEXTURES
    + "mask.png": "3af7d6148c94ad30f60ce0dd857bdcb36a2cad12f25c08bebb54e94b42445921",
    TEXTURES
    + "ring.png": "0d0b96c127b4feb202bd5eaf1f0629515fe454abde266da3fc99edcb20e04032",
}


def verified_assets(reference=None):
    """Return worker archive members. A provided local tree takes precedence."""
    members = {}
    for name, expected in ASSETS.items():
        if reference is not None and Path(reference).is_dir():
            stream = (Path(reference) / name).open("rb")
        else:
            stream = urlopen(BASE + name, timeout=30)
        with stream:
            data = stream.read(256 * 1024 + 1)
        if sha256(data).hexdigest() != expected:
            raise ValueError(f"native image asset checksum mismatch: {name}")
        members["plugin_image_assets/" + Path(name).name] = data
    names = tuple(Path(name).name for name in ASSETS if name.startswith(TEXTURES))
    cards = tuple(Path(name).name for name in ASSETS if name.startswith(CARD))
    members["plugin_texture_names.py"] = f"TEXTURES = {names!r}\nCARD_TEXTURES = {cards!r}\n".encode()
    return members
