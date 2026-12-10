"""App factory for the derived stac-auth-proxy image (R-3).

Builds upstream's app, then swaps its single ``EnforceAuthMiddleware`` entry
for the claim-aware subclass so ``AUTH_BEARER_AUDIENCE_CLAIM`` takes effect.
The setting is resolved eagerly: a bad value stops the proxy at startup.
With the write policy configured, it also adds the refusal of direct
collection writes (#215) just inside the auth middleware.
"""

from __future__ import annotations

import logging
import os

import stac_auth_proxy
from fastapi import FastAPI
from stac_auth_proxy import Settings
from stac_auth_proxy.middleware import Cql2BuildFilterMiddleware, EnforceAuthMiddleware
from starlette.middleware import Middleware

from stac_higher_proxy_policy.audience import (
    ClaimAwareEnforceAuthMiddleware,
    resolve_audience_claim,
)
from stac_higher_proxy_policy.collection_writes import RefuseDirectCollectionWritesMiddleware
from stac_higher_proxy_policy.factory import ExternallyWritableItemsFilter

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    claim = resolve_audience_claim(os.environ)
    app = stac_auth_proxy.create_app(settings)
    indexes = [i for i, m in enumerate(app.user_middleware) if m.cls is EnforceAuthMiddleware]
    if len(indexes) != 1:
        raise RuntimeError(
            "upstream stac-auth-proxy no longer registers exactly one EnforceAuthMiddleware; "
            "re-check the derived image against the new version (ADR 0015)"
        )
    entry = app.user_middleware[indexes[0]]
    if claim == "client_id" and not entry.kwargs.get("allowed_jwt_audiences"):
        # Mirrors upstream's `aud` semantics (no list, no check), but in this
        # mode that means any app client in the user pool gets through.
        logger.warning(
            "AUTH_BEARER_AUDIENCE_CLAIM=client_id with empty ALLOWED_JWT_AUDIENCES: "
            "tokens from any client of the identity provider are accepted"
        )
    # Starlette builds the middleware stack lazily on the first request, so an
    # in-place swap here is picked up. One code path in both claim modes.
    app.user_middleware[indexes[0]] = Middleware(
        ClaimAwareEnforceAuthMiddleware, *entry.args, **entry.kwargs, audience_claim=claim
    )

    # #215: with the write policy loaded (enforced mode), collection writes go
    # only through the BFF. Just inside the auth middleware (user_middleware[0]
    # is the outermost), so an anonymous write is still upstream's 401.
    policy = _write_policy(app)
    if policy is not None:
        app.user_middleware.insert(
            indexes[0] + 1,
            Middleware(
                RefuseDirectCollectionWritesMiddleware, is_bff_request=policy.is_bff_request
            ),
        )
    return app


def _write_policy(app: FastAPI) -> ExternallyWritableItemsFilter | None:
    """The configured items filter when it is this package's policy, else None.

    Bypass mode configures no items filter, so it stays a pass-through.
    """
    for m in app.user_middleware:
        if m.cls is Cql2BuildFilterMiddleware:
            policy = m.kwargs.get("items_filter")
            if isinstance(policy, ExternallyWritableItemsFilter):
                return policy
    return None
