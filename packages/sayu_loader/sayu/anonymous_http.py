"""Serve anonymous worker reads inside one current bound SDK callback."""

import asyncio
import base64

from .. import _api_v2 as ygl
from . import catalog_sources as catalog
from .anonymous_sources import (
    DATASETS, DATASET_BODY_LIMIT, DATASET_SOURCES, MAX_BODY, SOURCES,
    dataset_command, valid_body,
)
from .linked_media import InvocationMedia, MediaBudget
from .media_sources import PUBLISHED_MEDIA


class AnonymousReads:
    def __init__(self, profile, nonce, http, context=None):
        self.profile = profile
        self.specs = SOURCES.get(profile, {})
        self.nonce = nonce
        self.http = http
        self.sequence = 0
        self.dataset_access = dataset_command(profile, context)
        self.attachments = {}
        self.dataset_media = {}
        if self.dataset_access:
            dataset_budget = MediaBudget(32)
            for spec in PUBLISHED_MEDIA:
                if spec.route == profile:
                    port = InvocationMedia(spec, ygl, http, nonce, dataset_budget if spec.dataset else None)
                    self.attachments[spec.media_source] = port
                    if spec.dataset:
                        self.dataset_media.setdefault(spec.dataset, []).append(port)
                    else:
                        self.attachments[spec.parent_source] = port

    def close(self):
        for port in set(self.attachments.values()):
            port.close()

    async def reply(self, frame):
        # A malformed or stale frame is a stream error. The outer exchange
        # retires that worker without replaying the request.
        source = frame.get("get")
        media = self.attachments.get(source) if isinstance(source, str) else None
        is_catalog = source == catalog.SOURCE and self.profile in catalog.MODULES
        is_dataset = isinstance(source, str) and source in DATASET_SOURCES
        fields = {"get", "invocation", "seq", "timeout_ms"}
        if is_catalog or is_dataset or media is not None:
            fields.add("selector")
        if (
            set(frame) != fields
            or frame["invocation"] != self.nonce
        ):
            raise ValueError("invalid anonymous read frame")
        if not (is_catalog or is_dataset or media is not None) and (
            not isinstance(source, str) or source not in self.specs
        ):
            raise ValueError("undeclared anonymous read")
        budget = frame["timeout_ms"]
        if type(budget) is not int or not 1 <= budget <= (1300 if is_catalog else 4000):
            raise ValueError("invalid source timeout")
        sequence = frame["seq"]
        if type(sequence) is not int or sequence != self.sequence + 1:
            raise ValueError("stale anonymous read")
        self.sequence = sequence
        headers = None
        if media is not None:
            reply = {"source": source, "invocation": self.nonce, "seq": sequence}
            selector = frame["selector"]
            try:
                async with asyncio.timeout(budget / 1000):
                    if source == media.spec.parent_source and selector == "index":
                        data = await media.parent()
                    elif source == media.spec.media_source and isinstance(selector, str):
                        data = await media.media(selector)
                    else:
                        raise ValueError("invalid public attachment request")
            except ygl.SourceHttpError as exc:
                return {**reply, "error": exc.code, "status": exc.status_code}
            except TimeoutError:
                return {**reply, "error": "timeout"}
            except (ValueError, ygl.AccessDenied, ygl.ServiceUnavailable):
                return {**reply, "error": "unavailable"}
            return {**reply, "status": 200, "body": base64.b64encode(data).decode("ascii")}
        if is_dataset:
            selector = frame["selector"]
            spec = DATASETS.get(selector) if isinstance(selector, str) else None
            if spec is None or (spec.source, spec.route) != (source, self.profile):
                raise ValueError("undeclared public dataset")
            host, path, query, headers = spec.host, spec.path, spec.query, dict(spec.headers)
        elif is_catalog:
            path, query = catalog.query_for(frame["selector"])
            host = catalog.HOST
        else:
            host, path, query, shape = self.specs[source]
        result = {
            "source": source,
            "invocation": self.nonce,
            "seq": sequence,
            "error": "unavailable",
        }
        if is_dataset and not self.dataset_access:
            return result
        refresh = []
        if is_dataset:
            for port in self.dataset_media.get(selector, ()):
                port.invalidate_parent()
                refresh.append((port, port.revision))
        try:
            async with asyncio.timeout(budget / 1000):
                response = await self.http.fetch(
                    ygl.HttpRequest(source, path, query=query, headers=headers)
                )
        except TimeoutError:
            return {**result, "error": "timeout"}
        except ygl.SourceHttpError as exc:
            return {**result, "error": exc.code, "status": exc.status_code}
        except (ygl.AccessDenied, ygl.ServiceUnavailable):
            return result
        if response.final_url != f"https://{host}{path}" or type(response.body) is not bytes:
            return result
        if is_catalog or is_dataset:
            limit = DATASET_BODY_LIMIT if is_dataset else catalog.MAX_BODY
            if not 100 <= response.status_code <= 599 or len(response.body) > limit:
                return result
            if refresh and response.status_code == 200:
                # This publisher delivers JSON as text/html. Only a decoded, bounded
                # JSON document from the exact registered GET can issue tickets.
                types = [v.partition(";")[0].strip().lower() for k, v in response.headers.items() if k.lower() == "content-type"]
                if types in (["application/json"], ["text/html"]):
                    for port, revision in refresh:
                        try:
                            await port.bind_parent(response.body, revision)
                        except ValueError:
                            # This document has no attachment authority. Its bytes
                            # remain available to ordinary dataset consumers.
                            pass
            return {
                "source": source,
                "invocation": self.nonce,
                "seq": sequence,
                "status": response.status_code,
                "body": base64.b64encode(response.body).decode("ascii"),
            }
        if (
            response.status_code != 200
            or not 0 < len(response.body) <= MAX_BODY
            or not valid_body(shape, response.body)
        ):
            return result
        return {
            "source": source,
            "invocation": self.nonce,
            "seq": sequence,
            "body": base64.b64encode(response.body).decode("ascii"),
        }
