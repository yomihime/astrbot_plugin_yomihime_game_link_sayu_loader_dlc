"""Host-issued grants for the three GsCore image services. No ambient authority."""

import asyncio
import ipaddress
from io import BytesIO
import json
import os
import re
import sys
from urllib.parse import quote, urlsplit


_SMMS = "https://sm.ms/api/v2"
_ENDPOINT = re.compile(
    r"https://(?:[a-z0-9][a-z0-9-]*\.)+[a-z][a-z0-9-]*(?::[1-9][0-9]{0,4})?(?:/[A-Za-z0-9_.~-]*)*"
)
_HASH = re.compile(r"[A-Za-z0-9_-]{1,256}")


def validate_grants(grants):
    """Shared by the local builder and worker. Never accept secrets in grants."""
    if type(grants) not in (tuple, list):
        raise ValueError("expected a list of upload grants")
    seen = set()
    for grant in grants:
        provider = grant.get("provider") if type(grant) is dict else None
        if provider not in ("custom", "smms", "s3"):
            raise ValueError("unknown upload provider")
        fields = {"provider", "endpoint", "operations"}
        if provider == "s3":
            fields.add("bucket")
        if set(grant) != fields:
            raise ValueError("unexpected upload grant fields")
        endpoint, ops, bucket = grant["endpoint"], grant["operations"], grant.get("bucket")
        if (type(endpoint) is not str or not _ENDPOINT.fullmatch(endpoint)
                or any(p in (".", "..") for p in endpoint.split("/"))
                or (provider == "smms" and endpoint != _SMMS)):
            raise ValueError("expected an exact HTTPS upload endpoint without credentials or query")
        urlsplit(endpoint).port  # Validate the explicit port, if present.
        if provider == "s3" and (
            type(bucket) is not str or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket)
            or ".." in bucket
        ):
            raise ValueError("expected an explicit S3 bucket")
        if (type(ops) not in (tuple, list) or "upload" not in ops
                or any(op not in ("upload", "delete") for op in ops)
                or len(set(ops)) != len(ops) or (provider == "custom" and "delete" in ops)):
            raise ValueError("expected upload and optionally SMMS or S3 delete")
        key = provider, endpoint, bucket
        if key in seen:
            raise ValueError("duplicate upload target")
        seen.add(key)
    return grants


def _grants(entries):
    return frozenset(
        (grant["provider"], grant["endpoint"], grant.get("bucket"), op)
        for grant in validate_grants(entries) for op in grant["operations"]
    )


def _allowed():
    profile = sys.modules.get("game_profile")
    if getattr(profile, "OFFLINE", True) or getattr(profile, "PUBLIC_RESOURCES_ONLY", False):
        return frozenset()
    return _grants(getattr(profile, "UPLOAD_GRANTS", ()))


def create_upload_service(grants):
    rights = _grants(grants) & _allowed()
    return _UploadService(rights) if rights else None


def _resolver(endpoint):
    from aiohttp.resolver import ThreadedResolver
    from port_errors import Unsupported

    target = urlsplit(endpoint)

    class Resolver(ThreadedResolver):
        async def resolve(self, host, port=0, family=0):
            if (host, port) != (target.hostname, target.port or 443):
                raise Unsupported("unexpected upload destination")
            rows = await super().resolve(host, port, family)
            addresses = [ipaddress.ip_address(row["host"]) for row in rows]
            if not rows or any(not addr.is_global or addr.is_multicast for addr in addresses):
                raise Unsupported("upload requires a public address")
            return rows

    return Resolver()


def _body(files):
    from port_errors import Unsupported
    from sayu_compat import MAX_INPUT_IMAGE_BYTES

    if type(files) is not BytesIO:
        raise Unsupported("upload requires an in-memory byte stream")
    with files.getbuffer() as view:
        if view.nbytes > MAX_INPUT_IMAGE_BYTES:
            raise Unsupported("upload exceeds the worker byte limit")
    return files


async def _request(url, headers, data):
    from port_errors import Unsupported

    try:
        import aiohttp
    except ImportError:
        raise Unsupported("image upload requires aiohttp") from None
    connector = aiohttp.TCPConnector(resolver=_resolver(url))
    async with aiohttp.ClientSession(connector=connector, trust_env=False) as client:
        async with client.request(
            "GET" if data is None else "POST", url=url, headers=headers, data=data,
            timeout=aiohttp.ClientTimeout(total=300), allow_redirects=False,
        ) as response:
            if 300 <= response.status < 400:
                raise Unsupported("upload redirect rejected")
            content = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                if len(content) + len(chunk) > 1024 * 1024:
                    raise Unsupported("image service response exceeds limit")
                content.extend(chunk)
            if response.content_type != "application/json" and not response.content_type.endswith("+json"):
                raise aiohttp.ContentTypeError(
                    response.request_info, response.history, status=response.status,
                    message="unexpected image service response type",
                )
            return json.loads(content.decode(response.charset or "utf-8")) if content.strip() else None


def _s3_client(endpoint, credentials):
    from port_errors import Unsupported

    try:
        import aioboto3
        from aiobotocore.config import AioConfig
        from aiobotocore.httpsession import AIOHTTPSession
        from aiobotocore.session import AioSession
    except ImportError:
        raise Unsupported("S3 upload requires aioboto3 and aiobotocore") from None
    # aiobotocore 2.12 sends requests through aiohttp with its redirect default.
    # Block at that boundary as well as rejecting SDK region-redirect retries.
    if not hasattr(AIOHTTPSession, "_get_session"):
        raise Unsupported("S3 client cannot enforce the redirect policy")

    class DirectSession(AIOHTTPSession):
        async def _get_session(self, proxy_url):
            if proxy_url is not None:
                raise Unsupported("S3 upload proxy rejected")
            session = await super()._get_session(None)

            class Direct:
                def request(self, *args, **kwargs):
                    kwargs["allow_redirects"] = False
                    return session.request(*args, **kwargs)

            return Direct()

    access, secret, region = credentials
    core = AioSession()
    for name, value in (("config_file", os.devnull), ("credentials_file", os.devnull),
                        ("profile", None), ("data_path", None), ("csm_enabled", False)):
        core.set_config_variable(name, value)
    session = aioboto3.Session(
        aws_access_key_id=access, aws_secret_access_key=secret, botocore_session=core
    )
    config = AioConfig(
        connector_args={"resolver": _resolver(endpoint)}, http_session_cls=DirectSession,
        defaults_mode="standard", ignore_configured_endpoint_urls=True,
        signature_version="s3v4", proxies={}, retries={"total_max_attempts": 1},
        s3={"addressing_style": "path", "use_accelerate_endpoint": False},
        use_dualstack_endpoint=False, use_fips_endpoint=False,
    )
    return session.client(
        "s3", endpoint_url=endpoint, config=config, verify=True, region_name=region or "us-east-1"
    )


def _s3_guard(client, expected, method, check):
    from port_errors import Unsupported

    def guard(request, **kwargs):
        check()
        if request.url != expected or request.method != method:
            raise Unsupported("unexpected S3 request target")

    def reject_redirect(response, **kwargs):
        if response is not None and 300 <= response[0].status_code < 400:
            raise Unsupported("S3 redirect rejected")

    client.meta.events.register_first("before-send.s3", guard)
    client.meta.events.register_first("needs-retry.s3", reject_redirect)


class _UploadService:
    def __init__(self, rights):
        self.rights = rights
        self._active = None
        self._owned = {}
        self._deleting = set()

    def bind(self, active):
        if self._active is not None:
            raise ValueError("upload service already bound to a generation")
        self._active = active

    def close(self):
        self.rights = frozenset()
        self._owned.clear()

    def _check(self, provider, endpoint, credentials, bucket=None, operation="upload"):
        from gsuid_core.utils.plugins_config.gs_config import pic_upload_config
        from port_errors import Unsupported
        from service_settings import check_service_mutation

        check_service_mutation()

        def config(name):
            return pic_upload_config.get_config(name).data

        if self._active is None:
            raise Unsupported("image service has no active generation")
        self._active()
        target = provider, endpoint, bucket, operation
        if (target not in self.rights or target not in _allowed()
                or config("EnablePicSrv") is not True or config("PicUploader") != provider):
            raise Unsupported("image service operation outside the host grant")
        if provider == "s3":
            expected = tuple(config("s3_" + item) for item in ("access_key", "secret_key", "region"))
            if (config("s3_endpoint") != endpoint or config("s3_bucket") != bucket or expected != credentials
                    or not all(isinstance(value, str) and value.strip() for value in expected[:2])):
                raise Unsupported("S3 requires the configured target and explicit credentials")
        elif provider == "smms":
            token = config("smms_token")
            if not token.strip() or credentials != {"Authorization": token}:
                raise Unsupported("SMMS requires the configured token")
        else:
            if (config("custom_url") != endpoint or credentials != json.loads(config("custom_header"))
                    or not isinstance(credentials, dict) or any(
                        not isinstance(k, str) or not isinstance(v, str)
                        or k.lower() in {"host", "content-length", "transfer-encoding", "proxy-authorization"}
                        or not re.fullmatch(r"[a-zA-Z0-9_-]+", k) or "\r" in v or "\n" in v
                        for k, v in credentials.items()
                    )):
                raise Unsupported("custom upload requires the configured endpoint and headers")

    async def http(self, provider, endpoint, headers, files, *, auto=False):
        from port_errors import Unsupported

        if provider not in ("smms", "custom"):
            raise Unsupported("unsupported HTTP image service")
        self._check(provider, endpoint, headers)
        if auto:
            self._check(provider, endpoint, headers, operation="delete")
        custom = provider == "custom"
        raw = await _request(
            endpoint if custom else endpoint + "/upload", dict(headers),
            {"file" if custom else "smfile": _body(files).getvalue()},
        )
        self._check(provider, endpoint, headers)
        if (not custom and (provider, endpoint, None, "delete") in self.rights
                and isinstance(raw, dict) and raw.get("success") and isinstance(raw.get("data"), dict)):
            key = raw["data"].get("hash")
            if isinstance(key, str) and _HASH.fullmatch(key):
                self._owned[provider, endpoint, None, key] = dict(headers)
        return raw

    async def s3(self, endpoint, credentials, bucket, key, files, *, auto=False):
        from port_errors import Unsupported

        target = "s3", endpoint, bucket, key

        def check():
            self._check("s3", endpoint, credentials, bucket)
            if target in self._deleting:
                raise Unsupported("S3 key deletion in progress")
            if auto:
                self._check("s3", endpoint, credentials, bucket, "delete")

        check()
        if (not key or key.startswith("/") or "\\" in key or len(key.encode()) > 1024
                or any(part in (".", "..") for part in key.split("/"))):
            raise Unsupported("invalid S3 object key")
        path = f"{endpoint.rstrip('/')}/{bucket}/{quote(key)}"
        params = {"Bucket": bucket, "Key": key}
        with _body(files).getbuffer():
            async with _s3_client(endpoint, credentials) as client:
                _s3_guard(client, path, "PUT", check)
                check()
                await client.put_object(**params, Body=files)
                check()
                if ("s3", endpoint, bucket, "delete") in self.rights:
                    self._owned[target] = list(credentials)
                url = await client.generate_presigned_url(ClientMethod="get_object", Params=params)
                check()
                if url.partition("?")[0] != path:
                    raise Unsupported("unexpected signed image destination")
                return url

    def delete(self, provider, endpoint, credentials, key, bucket=None):
        # Capture this upload before the delayed task runs. A newer PUT of
        # the same key invalidates the earlier task's deletion authority.
        target = provider, endpoint, bucket, key
        return self._delete(target, credentials, self._owned.get(target))

    async def _delete(self, target, credentials, receipt):
        from port_errors import Unsupported

        provider, endpoint, bucket, key = target

        def check():
            self._check(provider, endpoint, credentials, bucket, "delete")
            if (receipt is None or self._owned.get(target) is not receipt
                    or receipt != (list(credentials) if provider == "s3" else credentials)):
                raise Unsupported("deletion requires an object uploaded by this generation")

        check()
        await asyncio.sleep(30)
        check()
        if target in self._deleting:
            raise Unsupported("image deletion in progress")
        self._deleting.add(target)
        try:
            if provider == "smms":
                await _request(endpoint + "/delete/" + key, dict(credentials), None)
            else:
                async with _s3_client(endpoint, credentials) as client:
                    _s3_guard(client, f"{endpoint.rstrip('/')}/{bucket}/{quote(key)}", "DELETE", check)
                    check()
                    await client.delete_object(Bucket=bucket, Key=key)
            if self._owned.get(target) is receipt:
                del self._owned[target]
        finally:
            self._deleting.discard(target)
