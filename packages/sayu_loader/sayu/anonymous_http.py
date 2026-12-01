"""Serve anonymous worker reads inside one current bound SDK callback."""

import asyncio
import base64

from .. import _api_v2 as ygl
from . import catalog_sources as catalog
from .anonymous_sources import (
    DATASETS, DATASET_BODY_LIMIT, DATASET_SOURCES, MAX_BODY, SOURCES,
    dataset_command, valid_body,
)


class AnonymousReads:
    def __init__(self, profile, nonce, http, context=None):
        self.profile = profile
        self.specs = SOURCES.get(profile, {})
        self.nonce = nonce
        self.http = http
        self.sequence = 0
        self.dataset_access = dataset_command(profile, context)

    async def reply(self, frame):
        # A malformed or stale frame is a stream error. The outer exchange
        # retires that worker without replaying the request.
        source = frame.get("get")
        is_catalog = source == catalog.SOURCE and self.profile in catalog.MODULES
        is_dataset = isinstance(source, str) and source in DATASET_SOURCES
        fields = {"get", "invocation", "seq", "timeout_ms"}
        if is_catalog or is_dataset:
            fields.add("selector")
        if (
            set(frame) != fields
            or frame["invocation"] != self.nonce
        ):
            raise ValueError("invalid anonymous read frame")
        if not (is_catalog or is_dataset) and (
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
