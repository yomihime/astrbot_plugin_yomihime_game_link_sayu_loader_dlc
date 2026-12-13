"""Run the unchanged Waves stamina command across publisher-side session expiration.

Native: --profile waves --mode native --current --output FILE. SDK: --current --native ENROLLMENT_ORACLE
--core CORE --package ZIP --sha256 SHA --output FILE [--expect-frozen49].
An optional --assets JSON maps public resource-relative paths to [local file,SHA256].
The account and stamina databases start empty on both sides.
Use --images DIR to retain the two synthetic cards. For a matched Windows font
environment add --private-font-path to the native run. Run
compare NATIVE_JSON SDK_JSON [--equal-pixels] for the business and image checks.
Use --check-delivery on the SDK run and comparison to require the complete
private PNG at the AstrBot adapter's test event on both reads.
Pass --check-receiver to the SDK run and comparison to verify the receiving
bot stored by the original handler before and after reopening its database.
"""

import argparse
import ast
import asyncio
import base64
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
import os
import shutil
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import upstream_account_contract as native
from player_delivery_contract import add_core_archive_options, check, offline_worker
from waves_role_list_contract import Scenario as RoleList, PUBLISHER_AGENT
from waves_refresh_dispatch_contract import stored

PREFIX = "/aki/roleBox/akiBox/"
LOGIN = "/user/login/log"
REFRESH = PREFIX + "refreshData"
BASE = PREFIX + "baseData"
DAILY = "/gamer/widget/game3/getData"
SESSION = "/aki/roleBox/requestToken"
FROZEN49 = "603c8a6f083df3912b4f3f909e0f72058b6edbd81d5dca7de2fb518e0d7d3f9d"
RECEIVER = "fixture"


def form_specs():
    return [
        (LOGIN, "account-status", "3.5.0"),
        (REFRESH, "role-data", "3"),
        (BASE, "role-data", "3"),
        (DAILY, "role-widget", "3"),
    ]


def payload(path, expire):
    if path == REFRESH and expire:
        return {"code": 10903, "msg": "数据令牌已失效", "data": None}
    values = dict(name="fixture", img="", cur=47, total=200)
    body = {}
    if path == DAILY:
        body = dict(
            gameId=3,
            userId=11,
            serverId="fixture",
            roleId=native.UID_A,
            roleName="Fixture",
            signInTxt="",
            hasSignIn=False,
            energyData={**values, "refreshTimeStamp": 0},
            livenessData=values,
            battlePassData=[],
        )
    elif path == BASE:
        body = dict(id=int(native.UID_A), name="Fixture", level=21)
    return dict(code=200, msg="success", data=body)


def assets(root, manifest):
    if not manifest:
        return {}
    result = {}
    for key, (source, digest) in json.loads(Path(manifest).read_bytes()).items():
        rel = Path(key)
        assert (
            len(rel.parts) == 2
            and rel.parts[0] in {"waves_avatar", "role_pile", "role_bg"}
            and rel.suffix.lower() in {".webp", ".png", ".jpg"}
        )
        dst = root / rel
        assert dst.resolve().is_relative_to(root.resolve())
        data = Path(source).read_bytes()
        assert sha256(data).hexdigest() == digest
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            assert dst.read_bytes() == data
        else:
            dst.write_bytes(data)
        result[key] = digest
    return result


def stamina_records(root):
    rows = []
    for path in sorted((*root.rglob("*.sqlite3"), *root.rglob("*.db"))):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute(
                "select 1 from sqlite_master where lower(name)='wavesstaminarecord'"
            ).fetchone():
                rows.extend(
                    dict(stamina=value, receiver=receiver)
                    for value, receiver in db.execute(
                        "select mr_value, bot_self_id from wavesstaminarecord"
                    )
                )
    return rows


def require_order(paths, expired):
    assert paths[:2] == [LOGIN, REFRESH], paths
    rest = paths[2:]
    if expired:
        assert rest[:1] == [SESSION], paths
        rest = rest[1:]
    assert sorted(rest) == sorted([BASE, DAILY]), paths


def enrollment():
    return next(t for k, _, t in native.scenarios("waves") if k == "credential_add")


def image_info(data):
    from PIL import Image

    with Image.open(BytesIO(data)) as image:
        image.load()
        return dict(
            size=image.size,
            format=image.format,
            bytes=len(data),
            sha256=sha256(data).hexdigest(),
            pixels=sha256(image.convert("RGB").tobytes()).hexdigest(),
        )


def rendering_observer(path):
    """Record only the pristine card and original renderer's text arguments."""

    def observe(frame, event, arg):
        if event != "call":
            return
        name = frame.f_code.co_name
        if (
            name == "convert_img"
            and frame.f_back
            and frame.f_back.f_code.co_name == "draw_stamina_img"
        ):
            canvas = frame.f_locals["img"].convert("RGB")
            item = dict(canvas=sha256(canvas.tobytes()).hexdigest())
        elif (
            name == "text"
            and frame.f_globals.get("__name__") == "PIL.ImageDraw"
            and frame.f_back
            and frame.f_back.f_code.co_filename.endswith("draw_waves_stamina.py")
        ):
            params = frame.f_locals
            font = params["font"]
            item = dict(
                text_sha=sha256(str(params["text"]).encode()).hexdigest(),
                xy=params["xy"],
                face=font.getname(),
                size=font.size,
                layout=int(font.layout_engine),
                anchor=params["anchor"],
                length=font.getlength(str(params["text"])),
            )
        else:
            return
        with path.open("a", encoding="utf8") as stream:
            stream.write(json.dumps(item) + "\n")

    return observe


def draws(path):
    return (
        [json.loads(line) for line in path.read_text("utf8").splitlines()]
        if path.exists()
        else []
    )


def watched_worker(archive, source, data):
    observer = rendering_observer(Path(data) / "card-trace.jsonl")

    def ready(frame, event, arg):
        if (
            event == "call"
            and frame.f_code.co_name == "send"
            and frame.f_globals.get("__name__") == "__main__"
            and frame.f_locals["message"].get("ready")
        ):
            sys.setprofile(observer)
            threading.setprofile(observer)

    sys.setprofile(ready)
    try:
        offline_worker(archive, source, data)
    finally:
        sys.setprofile(None)
        threading.setprofile(None)


def run_native():
    private_path = "--private-font-path" in sys.argv
    if private_path:
        sys.argv.remove("--private-font-path")
    backend, child = native.native, native.child
    cases = [
        ("bind", "A", "ww绑定" + native.UID_A),
        ("add", "A", enrollment()),
        ("expired", "A", "ww体力"),
    ]
    reopened = os.getenv("STAMINA_REOPEN") == "1"
    if reopened:
        cases = [("again", "A", "ww体力")]

    async def exercise(key, mode, work, *args):
        assert key == "waves" and mode == "native"
        facts = {}

        @asynccontextmanager
        async def provider(*a, **kw):
            async with backend(*a, **kw) as (send, handlers):
                import aiohttp

                mod = next(
                    m
                    for n, m in sys.modules.items()
                    if n.endswith(".utils.image")
                    and hasattr(m, "AVATAR_PATH")
                    and "XutheringWavesUID" in n
                )
                included = assets(mod.AVATAR_PATH.parent, os.getenv("STAMINA_ASSETS"))
                original = aiohttp.ClientSession._request
                stage = None
                wire = []
                issued = "synthetic-session-expired" if reopened else None

                async def external(session, method, url, **opts):
                    nonlocal issued
                    response = await original(session, method, url, **opts)
                    peer = urlsplit(str(url))
                    if peer.hostname != "api.kurobbs.com":
                        return response
                    path = peer.path
                    opts_headers = {k.lower(): v for k, v in opts["headers"].items()}
                    if path in {p for p, _, _ in form_specs()}:
                        assert method == "POST"
                        data = opts.get("data") or {}
                        if path == LOGIN:
                            assert (
                                not data
                                and opts_headers["devcode"] == native.DEVICE
                                and opts_headers["version"] == "3.5.0"
                            )
                        else:
                            assert (
                                data["roleId"] == native.UID_A
                                and str(data["gameId"]) == "3"
                            )
                            assert opts_headers[
                                "did"
                            ] == native.DEVICE and opts_headers["devcode"].endswith(
                                ", " + PUBLISHER_AGENT
                            )
                        if path in {LOGIN, DAILY}:
                            assert opts_headers["token"] == native.SYNTHETIC
                        if path == DAILY:
                            assert (data["type"], data["sizeType"]) == ("2", "1")
                        wire.append(
                            dict(
                                path=path,
                                headers=sorted(opts_headers),
                                form=sorted(data),
                                role=(not data or data["roleId"] == native.UID_A),
                            )
                        )
                        if path != LOGIN:
                            assert opts_headers["b-at"] == issued
                        return type(response)(payload(path, stage == "expired"))
                    if path == SESSION:
                        wire.append(dict(path=path))
                        issued = "synthetic-session-" + stage
                        return type(response)(
                            dict(code=200, msg="success", data={"accessToken": issued})
                        )
                    return response

                async def observed(actor, text, n, adapter):
                    nonlocal stage
                    stage = cases[n][0]
                    wire.clear()
                    pre = stored(work / "data")
                    previous_records = stamina_records(work / "data")
                    trace = work / "data" / "card-trace.jsonl"
                    start = len(draws(trace))
                    observer = rendering_observer(trace)
                    sys.setprofile(observer)
                    threading.setprofile(observer)
                    try:
                        parts = await send(actor, text, n, adapter, bot_self_id=RECEIVER)
                    finally:
                        sys.setprofile(None)
                        threading.setprofile(None)
                    observed.diagnostics = send.diagnostics
                    after = stored(work / "data")
                    if stage in {"expired", "again"}:
                        records = stamina_records(work / "data")
                        facts[stage] = dict(
                            wire=wire[:],
                            render=draws(trace)[start:],
                            parts=parts,
                            stamina=[r["stamina"] for r in records],
                            previous_records=previous_records,
                            records=records,
                            rotated=pre[0]["bat"] != after[0]["bat"],
                            persisted=after[0]["bat"] == issued,
                        )
                    return parts

                compact = native.compact

                def observed_part(kind, data):
                    if kind == "image" and isinstance(data, str):
                        raw = base64.b64decode(data.removeprefix("base64://"))
                        details = image_info(raw)
                        if stage in ("expired", "again") and os.getenv(
                            "STAMINA_IMAGES"
                        ):
                            assert details["format"] == "JPEG"
                            (work / "data" / ("fixture-" + stage + ".jpg")).write_bytes(
                                raw
                            )
                        return {"image": details}
                    return compact(kind, data)

                with (
                    patch.object(aiohttp.ClientSession, "_request", external),
                    patch.object(native, "compact", observed_part),
                ):
                    yield observed, handlers
                facts["assets"] = included

        with (
            patch.object(native, "native", provider),
            patch.object(native, "scenarios", lambda _: cases),
        ):
            await child(key, mode, work, *args)
        for stage, expired in [("again", False)] if reopened else [("expired", True)]:
            row = facts[stage]
            require_order([i["path"] for i in row["wire"]], expired)
            assert (
                row["rotated"] == expired
                and row["persisted"]
                and row["stamina"] == [47]
            )
            if facts["assets"]:
                assert sum("image" in p for p in row["parts"]) == 1
        return facts

    native.child = exercise
    native.__file__ = __file__
    if "--child" in sys.argv:
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
    original = subprocess.run

    def spawn(*a, **kw):
        if private_path and "env" in kw and a and "--child" in a[0]:
            kw["env"].pop("PATH", None)
        if "env" in kw and os.getenv("STAMINA_ASSETS"):
            kw["env"]["STAMINA_ASSETS"] = os.environ["STAMINA_ASSETS"]
        if "env" in kw and os.getenv("STAMINA_IMAGES"):
            kw["env"]["STAMINA_IMAGES"] = "1"
        first = original(*a, **kw)
        if first.returncode or not a or "--child" not in a[0]:
            return first
        out = Path(a[0][a[0].index("--output") + 1])
        saved = json.loads(out.read_bytes())
        second = original(*a, **{**kw, "env": {**kw["env"], "STAMINA_REOPEN": "1"}})
        if not second.returncode:
            saved["reopened"] = json.loads(out.read_bytes())["again"]
            out.write_text(json.dumps(saved), "utf8")
            if os.getenv("STAMINA_IMAGES"):
                for stage in ("expired", "again"):
                    image = Path(kw["cwd"]) / "data" / ("fixture-" + stage + ".jpg")
                    if image.exists():
                        shutil.copyfile(
                            image,
                            Path(os.environ["STAMINA_IMAGES"])
                            / ("native-" + stage + ".jpg"),
                        )
        return second

    with patch.object(subprocess, "run", spawn):
        native.main()


def run_sdk():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("core", "native", "package", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--expect-frozen49", action="store_true")
    parser.add_argument("--current", action="store_true", help="Require the current reference on both sides")
    parser.add_argument("--check-receiver", action="store_true")
    parser.add_argument("--check-delivery", action="store_true")
    parser.add_argument("--core-commit", help="Verify the Core checkout against this full commit")
    add_core_archive_options(parser)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    assert not args.expect_frozen49 or args.sha256 == FROZEN49
    def core_revision():
        git = ["git", "-C", str(args.core)]
        revision = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        if args.core_commit is not None:
            assert revision == args.core_commit
        subprocess.run([*git, "diff", "--quiet", "HEAD", "--"], check=True)
        return revision

    revision = core_revision()
    args.profile, args.source = "waves", "sayu_waves_roles"
    with ZipFile(args.package) as z:
        binding = ast.literal_eval(
            ast.parse(z.read("packages/sayu_loader/sayu/runtime.py")).body[0].value
        )["waves"]
    assert sha256(Path(binding[3]).read_bytes()).hexdigest() == binding[4]
    with ZipFile(binding[3]) as z:
        tree = ast.parse(z.read("XutheringWavesUID/XutheringWavesUID/utils/api/api.py"))
    region = next(
        ast.literal_eval(n.value)
        for n in tree.body
        if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "SERVER_ID"
    )

    from current_reference import COMMIT, verified_cases
    from native_contract import REFERENCE_COMMIT

    if args.current:
        verified_cases(args.native.read_bytes(), "waves")

    class Scenario(RoleList):
        native_reference = COMMIT if args.current else REFERENCE_COMMIT
        worker_script = __file__
        command_images = args.check_delivery

        def observe_route(self, outcome):
            self.route = outcome.output

        async def observe_result(self, services, context, result):
            from yomihime_game_link_sdk import CacheVisibility

            self.images = {}
            if result.document is None:
                return
            for block in result.document.ordered_blocks:
                if block.kind == "image":
                    assert block.visibility.value == "private"
                    scope = await services.scopes.bind(context)
                    self.images[block.asset_id] = await scope.resources.read(
                        block.asset_id, visibility=CacheVisibility.USER
                    )

        def player_policy(self, owner):
            pol = super().player_policy(owner)
            changes = {"session_path": SESSION}
            if not args.expect_frozen49:
                from ygl_test_subject.services.player_resources import (
                    PlayerResourceForm,
                )

                changes["resources"] = tuple(
                    PlayerResourceForm(*s) for s in form_specs()
                )
            return replace(pol, path=SESSION, delivery=replace(pol.delivery, **changes))

        def external_peer(self, policy):
            from tests.fixtures.player_delivery import player_peer

            if args.expect_frozen49:
                from tests.fixtures.player_session import RoleSessionPeer as Parent
            else:
                from tests.fixtures.player_resource import ResourcePeer as Parent

            class Peer(Parent):
                expected_host = "api.kurobbs.com"
                expected_user_agent = PUBLISHER_AGENT
                client_address = "127.127.127.127"

                def __init__(self, *a):
                    super().__init__(*a)
                    self.roles["91"] = native.UID_A
                    self.known["91"] = (native.SYNTHETIC, native.DEVICE, ("3", "2"))
                    self.expire = False

                def resource_reply(self, account, path):
                    from aiohttp import web

                    res = payload(path, self.expire)
                    if path == REFRESH:
                        self.expire = False
                    return web.json_response(res)

            Peer.region = region
            return player_peer(policy, peer_class=Peer)

        def confirm(self, peer, sid):
            self.peer = peer
            return super().confirm(peer, sid)

        async def check_restart(self, command, enable, login, locked, digest):
            peer = self.peer
            included = assets(
                self.profile / "resources/XutheringWavesUID/resource",
                os.getenv("STAMINA_ASSETS"),
            )
            assert (
                await command("ww绑定" + native.UID_A, capability="account")
            ).status.value == "success"
            assert (await command(enrollment())).status.value == "success"
            peer.expire = True
            facts = {}
            for stage in ("expired", "reopened"):
                if stage == "reopened":
                    await enable(False)
                    await enable(True)
                before = stored(self.profile)
                previous_records = stamina_records(self.profile)
                trace = self.profile / "card-trace.jsonl"
                start = len(draws(trace))
                offset = len(peer.requests)
                sent = len(self.deliveries) if self.command_images else None
                out = await command(
                    "ww体力", bot_self_id=RECEIVER if args.check_receiver else None
                )
                after = stored(self.profile)
                records = stamina_records(self.profile)
                images = []
                if self.command_images:
                    assert self.route.status.value == "sent" and self.route.receipt is not None
                    ((target, message),) = self.deliveries[sent:]
                    assert target.endswith(":FriendMessage:alice")
                    (delivered,) = message.chain
                    (resource,) = self.images.values()
                    assert isinstance(delivered, bytes) and delivered == resource
                for block in out.document.ordered_blocks if out.document else ():
                    if block.kind == "image":
                        assert block.visibility.value == "private"
                        content = self.images.pop(block.asset_id)
                        images.append(image_info(content))
                        if os.getenv("STAMINA_IMAGES"):
                            assert images[-1]["format"] == "PNG"
                            target = Path(os.environ["STAMINA_IMAGES"]) / ("sdk-" + stage + ".png")
                            target.write_bytes(content)
                facts[stage] = dict(
                    paths=[r["path"] for r in peer.requests[offset:]],
                    blocks=[b.kind for b in out.document.ordered_blocks]
                    if out.document
                    else [],
                    status=out.status.value,
                    error=out.error.code.value if out.error else None,
                    rows=len(after),
                    images=images,
                    event_image=self.command_images,
                    render=draws(trace)[start:],
                    rotated=before[0]["bat"] != after[0]["bat"],
                    persisted=after[0]["bat"] == peer.session_values["91"],
                    stamina=[r["stamina"] for r in records],
                    before_stamina=[r["stamina"] for r in previous_records],
                    records=records,
                    previous_records=previous_records,
                )
            return dict(
                facts=facts,
                assets=included,
                package=digest,
                worker=locked[2],
                snapshot=locked[4],
            )

    with TemporaryDirectory(dir=args.output.resolve().parent) as tmp:
        root = Path(tmp)
        report = asyncio.run(
            check(args, root, Scenario(root, json.loads(args.native.read_bytes())))
        )
    assert core_revision() == revision
    report["reference"] = Scenario.native_reference
    report["enrollment_sha256"] = sha256(args.native.read_bytes()).hexdigest()
    report["core_commit"] = revision
    if args.core_archive_sha256:
        report["core_archive_sha256"] = args.core_archive_sha256
    args.output.write_text(json.dumps(report, indent=2), "utf8")
    for stage, row in report["facts"].items():
        if args.expect_frozen49:
            assert not row["paths"] and not row["rotated"] and row["stamina"] == []
        else:
            require_order(row["paths"], stage == "expired")
            assert (
                row["rotated"] == (stage == "expired")
                and row["persisted"]
                and row["stamina"] == [47]
            )
            if report["assets"]:
                assert row["blocks"] == ["image"] and row["status"] == "success"


def compare(native_path, sdk_path, *, equal_pixels=False, check_receiver=False, check_delivery=False):
    reference = json.loads(Path(native_path).read_bytes())
    sdk = json.loads(Path(sdk_path).read_bytes())
    assert (
        reference["reference"] == sdk["reference"]
        and reference["snapshot"] == sdk["snapshot"]
        and reference["assets"] == sdk["assets"]
        and sdk["assets"]
    )
    for stage in ("expired", "reopened"):
        left, right = reference[stage], sdk["facts"][stage]
        assert left["stamina"] == right["stamina"] == [47]
        if check_delivery:
            assert right["event_image"] is True
        if check_receiver:
            expected = [dict(stamina=47, receiver=RECEIVER)]
            previous = [] if stage == "expired" else expected
            assert left["previous_records"] == right["previous_records"] == previous
            assert left["records"] == right["records"] == expected
        assert left["rotated"] == right["rotated"] == (stage == "expired")
        assert left["persisted"] and right["persisted"]
        for paths in ([r["path"] for r in left["wire"]], right["paths"]):
            require_order(paths, stage == "expired")
        items = [
            [
                {k: r[k] for k in ("text_sha", "xy", "face", "size", "anchor")}
                for r in side["render"]
                if "text_sha" in r
            ]
            for side in (left, right)
        ]
        assert items[0] and items[0] == items[1]
        (native_image,) = [r["image"] for r in left["parts"] if "image" in r]
        (sdk_image,) = right["images"]
        assert native_image["size"] == sdk_image["size"] == [1150, 850]
        if equal_pixels:
            assert native_image["pixels"] == sdk_image["pixels"]
            assert left["render"] == right["render"]


if __name__ == "__main__":
    if "--images" in sys.argv:
        i = sys.argv.index("--images")
        folder = Path(sys.argv[i + 1]).resolve()
        folder.mkdir(exist_ok=True)
        os.environ["STAMINA_IMAGES"] = str(folder)
        del sys.argv[i : i + 2]
    if "--assets" in sys.argv:
        i = sys.argv.index("--assets")
        os.environ["STAMINA_ASSETS"] = str(Path(sys.argv[i + 1]).resolve())
        del sys.argv[i : i + 2]
    if sys.argv[1:2] == ["--worker-child"]:
        watched_worker(*sys.argv[2:])
    elif sys.argv[1:2] == ["compare"]:
        compare(
            *sys.argv[2:4],
            equal_pixels="--equal-pixels" in sys.argv,
            check_receiver="--check-receiver" in sys.argv,
            check_delivery="--check-delivery" in sys.argv,
        )
    elif "--mode" in sys.argv:
        run_native()
    else:
        run_sdk()
