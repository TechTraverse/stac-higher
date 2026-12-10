"""Refuse direct collection writes at the proxy (#215, ADR 0015 amendment).

Collection transactions (``POST /collections``, ``PUT``/``PATCH``/``DELETE
/collections/{id}``) never reach the items filter factory, and upstream's
``PRIVATE_ENDPOINTS`` only requires a valid token for them, so before this
any logged-in member could create, change or delete any collection, skipping
the app's role check, group rule, audit log and byte clean-up.

Collection writes now go only through the app's BFF (ADR 0008): a write
without a valid ``X-BFF-Auth`` header is refused ``403``, the way
``bulk_items`` is refused without it. Reads (GET/HEAD/OPTIONS) and every
other path pass through untouched.

The middleware sits just inside the auth middleware, so an anonymous write is
still upstream's ``401`` and only an authenticated one gets this ``403``. It
matches paths like upstream's ``match_path`` widens its own rules (ignoring
case and one trailing slash), so no spelling the upstream would route as a
collection transaction slips past.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .factory import WRITE_METHODS

logger = logging.getLogger(__name__)

COLLECTION_WRITE_PATH = re.compile(r"^/collections(?:/(?P<collection_id>[^/]+))?/?$", re.IGNORECASE)


@dataclass
class RefuseDirectCollectionWritesMiddleware:
    """403 for a collection write that does not carry a valid ``X-BFF-Auth``."""

    app: ASGIApp
    # The items factory's constant-time check, so the secret has one owner.
    is_bff_request: Callable[[Mapping[str, str]], bool]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            method = str(scope.get("method") or "").upper()
            # The same path every upstream check uses (RejectAmbiguousPath
            # guarantees it equals the routed one).
            path = Request(scope).url.path
            if (
                method in WRITE_METHODS
                and COLLECTION_WRITE_PATH.match(path)
                and not self.is_bff_request(Headers(scope=scope))
            ):
                # Never log the header value; the path is not a secret.
                logger.info("refusing direct collection write (%s %s)", method, path)
                response = JSONResponse(
                    {
                        "code": "ForbiddenError",
                        "description": (
                            "Collection writes are accepted only through the STAC Higher app."
                        ),
                    },
                    status_code=403,
                )
                return await response(scope, receive, send)
        await self.app(scope, receive, send)
