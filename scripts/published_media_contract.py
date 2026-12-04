"""Check a frozen package's optional publisher-linked sources against Core over controlled HTTP."""

import argparse
import asyncio
import base64
import hashlib
from importlib import import_module
from io import BytesIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from PIL import Image


async def check(package, digest, core, temp):
    assert hashlib.sha256(package.read_bytes()).hexdigest() == digest
    sys.path.insert(0, str(core.parent))

    def load(name):
        return import_module(core.name + "." + name)

    sdk = load("yomihime_game_link_sdk")
    sys.modules["sayu_loader._api_v2"] = sdk
    with ZipFile(package) as archive:
        files = json.loads(archive.read("release.json"))["files"]
        for entry in files:
            assert (
                hashlib.sha256(archive.read(entry["path"])).hexdigest()
                == entry["sha256"]
            )
        for name in archive.namelist():
            if name.startswith("packages/") and name.endswith(".py"):
                archive.extract(name, temp)
        proto = load("extensions.hot_update_protocol")
        manifest = load("extensions.disk_manifest").parse_manifest(
            proto.b05_manifest_bytes(
                proto.parse_package_manifest(
                    archive.read("packages/sayu_loader/yomihime.manifest.json"),
                    host_install=True,
                )
            )
        )
    sys.path.insert(0, str(temp / "packages"))
    from sayu_loader.sayu.anonymous_http import AnonymousReads
    from sayu_loader.sayu.media_sources import PUBLISHED_MEDIA, attachment_key

    media = next(m for m in PUBLISHED_MEDIA if m.route == "sayugs")
    route = next(r for r in manifest.modules if r.route == media.route)
    names = {media.parent_source, media.media_source}
    assert names == {
        s.source_id
        for s in route.sources
        if s.source_id in names
        and s.max_redirects == 0
        and not s.credential_ref
        and not s.authorization_only
    }
    assert not any(names.intersection(c.required_sources) for c in route.capabilities)
    url = (
        "https://"
        + media.media_host
        + "/upload/ann/2026/01/02/"
        + "a" * 32
        + "_17_transformed.png"
    )
    jpg_url = url.replace("_transformed.png", ".jpg")
    parent = json.dumps(
        {
            "123": {"banner": {"CHS": url, "EN": "https://other.invalid/wrong.png"}},
            "456": {"banner": {"CHS": jpg_url}},
        }
    ).encode()
    stream = BytesIO()
    Image.new("RGB", (20, 15), "orange").save(stream, format="PNG")
    png = stream.getvalue()
    responses = {
        media.parent_path: (200, "application/json", parent),
        url.removeprefix("https://" + media.media_host): (200, "image/png", png),
    }
    sent = []

    async def origin(req):
        sent.append(req.path)
        assert (
            req.method == "GET"
            and not req.query
            and req.credential_ref is None
            and req.body is None
        )
        status, mime, body = responses[req.path]
        return sdk.HttpResponse(status, {"Content-Type": mime}, body)

    active = True

    def verify():
        if not active:
            raise sdk.AccessDenied()

    async def allowed():
        verify()

    module = manifest.global_module_id(media.route)
    ctx = sdk.InvocationView(
        "fixture",
        sdk.InvocationOrigin.COMMAND,
        "actor",
        "conversation",
        module,
        1,
        1,
        capability_id="direct",
    )

    def session(nonce):
        http = load("infrastructure.http").SourceHttpService(
            route.sources, origin, module_id=module
        )
        bound = load("services.module_services")._BoundHttp(
            http, verify, allowed, read_only=True
        )
        return AnonymousReads(media.route, nonce, bound, ctx)

    a = session("a" * 32)
    b = session("b" * 32)

    async def ask(port, source, selector):
        return await port.reply(
            {
                "get": source,
                "invocation": port.nonce,
                "seq": port.sequence + 1,
                "selector": selector,
                "timeout_ms": 2000,
            }
        )

    psha = hashlib.sha256(parent).hexdigest()
    for port in (a, b):
        result = await ask(port, media.parent_source, "index")
        assert base64.b64decode(result["body"], validate=True) == parent
    ticket = attachment_key(a.nonce, psha, url)
    assert "error" in await ask(b, media.media_source, ticket)
    assert "error" in await ask(
        a, media.media_source, attachment_key(a.nonce, psha, url.replace("17_", "18_"))
    )
    assert len(sent) == 2
    for _ in range(2):
        result = await ask(a, media.media_source, ticket)
        assert base64.b64decode(result["body"], validate=True) == png
    assert len(sent) == 4
    active = False
    # The module scope is retired by exchange.finally; no completed invocation retains its bytes.
    assert "error" in await ask(a, media.media_source, ticket)
    a.close()
    assert "error" in await ask(a, media.media_source, ticket)
    assert len(sent) == 4
    active = True
    key = attachment_key(b.nonce, psha, url)
    path = url.removeprefix("https://" + media.media_host)
    responses[path] = (503, "text/html", b"busy")
    result = await ask(b, media.media_source, key)
    assert result["status"] == 503 and result["error"] == "upstream_error"
    responses[path] = (200, "text/html", b"not an image")
    assert "error" in await ask(b, media.media_source, key)
    assert len(sent) == 6
    stream = BytesIO()
    Image.new("RGB", (37, 21), "navy").save(stream, format="JPEG", progressive=True)
    jpeg = stream.getvalue()
    image_path = jpg_url.removeprefix("https://" + media.media_host)
    responses[image_path] = (200, "image/jpeg", jpeg)
    port = session("c" * 32)
    await ask(port, media.parent_source, "index")
    jpg_ticket = attachment_key(port.nonce, psha, jpg_url)
    valid = await ask(port, media.media_source, jpg_ticket)
    assert base64.b64decode(valid["body"], validate=True) == jpeg
    active = False
    assert "error" in await ask(port, media.media_source, jpg_ticket)
    assert len(sent) == 8
    active = True
    responses[image_path] = (200, "image/png", jpeg)
    assert "error" in await ask(port, media.media_source, jpg_ticket)
    assert len(sent) == 9
    return {
        "package": digest,
        "origin_requests": sent,
        "image_sha256": hashlib.sha256(png).hexdigest(),
        "jpeg_sha256": hashlib.sha256(jpeg).hexdigest(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        report = asyncio.run(
            check(args.package.resolve(), args.sha256, args.core.resolve(), Path(tmp))
        )
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
