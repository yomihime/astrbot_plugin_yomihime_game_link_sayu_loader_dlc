"""Loopback-only MiniGG HTTP peer with an ephemeral certificate for the declared host."""

from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta
import socket
import ssl
from unittest.mock import patch

import aiohttp
from aiohttp import web

HOST = "info.minigg.cn"
WEAPON = "天空之刃"
QUERY = (("query", WEAPON), ("queryLanguages", "CN"), ("resultLanguage", "CN"))
CASES = ("gs查武器天空之刃1", "gs查武器天空之刃2")
LOCAL_COMMAND = "gs北斗用什么"


@asynccontextmanager
async def peer(folder, *, host=HOST, dataset_reply=None, extra_hosts=()):
    # The pixel-only child runs with the sample Pillow lock and never hosts TLS.
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    hosts = (host, *extra_hosts)
    observed = []
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name) for name in hosts]), False)
        .sign(key, hashes.SHA256())
    )
    ca, signing = folder / "peer.pem", folder / "peer-key.pem"
    ca.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    signing.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(ca, signing)
    client = ssl.create_default_context(cafile=str(ca))

    async def handler(r):
        params = list(map(list, r.query.items()))
        body = await r.read()
        credentials = any(
            k.lower()
            in (
                "authorization",
                "cookie",
                "proxy-authorization",
                "ds",
                "x-rpc-device_id",
            )
            for k in r.headers
        )
        request = {
            "method": r.method,
            "host": r.host,
            "path": r.path,
            "query": params,
            "body_bytes": len(body),
            "credential_header": credentials,
            "status": 400,
        }
        observed.append(request)
        if dataset_reply is not None:
            if r.method != "GET" or r.host not in hosts or body or credentials:
                raise web.HTTPBadRequest()
            return dataset_reply(r, request)
        if (
            r.method != "GET"
            or r.host != host
            or r.path != "/weapons"
            or body
            or credentials
        ):
            raise web.HTTPBadRequest()
        q = tuple(r.query.items())
        if q == QUERY:
            request["status"] = 200
            return web.json_response({"name": WEAPON, "mainStatText": "元素充能效率"})
        if q in (QUERY + (("stats", "1"),), QUERY + (("stats", "2"),)):
            request["status"] = 200
            level = int(r.query["stats"])
            return web.json_response(
                {
                    "level": level,
                    "ascension": 0,
                    "attack": 45.9364 if level == 1 else 53.5,
                    "specialized": 0.12 if level == 1 else 0.135,
                }
            )
        if q == QUERY + (("stats", "3"),):
            request["status"] = 503
            raise web.HTTPServiceUnavailable()
        raise web.HTTPBadRequest()

    app = web.Application()
    app.router.add_route("*", "/{route:.*}", handler)
    async with AsyncExitStack() as stack:
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        stack.push_async_callback(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=server)
        await site.start()
        port = runner.addresses[0][1]

        async def resolve(connector, hostname, access_port, traces=None):
            if hostname not in hosts or access_port != 443:
                raise OSError("outside isolated test origin")
            return [
                dict(
                    hostname=hostname,
                    host="127.0.0.1",
                    port=port,
                    family=socket.AF_INET,
                    proto=socket.IPPROTO_TCP,
                    flags=0,
                )
            ]

        stack.enter_context(
            patch.object(aiohttp.TCPConnector, "_resolve_host", resolve)
        )
        stack.enter_context(
            patch.object(aiohttp.connector, "_SSL_CONTEXT_VERIFIED", client)
        )
        yield observed, port, ca
