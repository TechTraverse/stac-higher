"""Direct collection writes are refused without the BFF header (#215).

Two layers: the middleware alone around a stub app (what passes reaches the
stub), and ``create_app`` with the real policy configured as the helm chart
and the auth-enforced overlay configure it (wiring, ordering, end to end).
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from stac_auth_proxy import Settings
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.testclient import TestClient

from stac_higher_proxy_policy import ExternallyWritableItemsFilter
from stac_higher_proxy_policy.app import create_app
from stac_higher_proxy_policy.audience import AUDIENCE_CLAIM_ENV, ClaimAwareEnforceAuthMiddleware
from stac_higher_proxy_policy.collection_writes import RefuseDirectCollectionWritesMiddleware
from stac_higher_proxy_policy.factory import SECRET_ENV

SECRET = "test-bff-shared-secret"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(AUDIENCE_CLAIM_ENV, raising=False)
    monkeypatch.delenv(SECRET_ENV, raising=False)


async def _no_set() -> set[str]:
    return set()


def _policy() -> ExternallyWritableItemsFilter:
    return ExternallyWritableItemsFilter(bff_shared_secret=SECRET, set_loader=_no_set)


# --- the middleware alone ---------------------------------------------------


def _stub_client() -> TestClient:
    async def reached(request):
        return PlainTextResponse("upstream")

    stub = Starlette()
    stub.add_route(
        "/{path:path}", reached, methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"]
    )
    stub.add_middleware(
        RefuseDirectCollectionWritesMiddleware, is_bff_request=_policy().is_bff_request
    )
    return TestClient(stub)


COLLECTION_WRITES = [
    ("POST", "/collections"),
    ("POST", "/collections/"),
    ("PUT", "/collections/c1"),
    ("PATCH", "/collections/c1"),
    ("DELETE", "/collections/c1"),
    ("DELETE", "/collections/c1/"),
    ("DELETE", "/Collections/c1"),
    ("PUT", "/COLLECTIONS/c1"),
]


@pytest.mark.parametrize(("method", "path"), COLLECTION_WRITES)
def test_a_collection_write_without_the_header_is_refused(method, path):
    response = _stub_client().request(method, path, json={})
    assert response.status_code == 403
    assert response.json()["code"] == "ForbiddenError"


@pytest.mark.parametrize(("method", "path"), COLLECTION_WRITES)
def test_a_wrong_secret_is_refused(method, path):
    response = _stub_client().request(method, path, json={}, headers={"X-BFF-Auth": "wrong"})
    assert response.status_code == 403


@pytest.mark.parametrize(("method", "path"), COLLECTION_WRITES)
def test_a_bff_write_passes(method, path):
    response = _stub_client().request(method, path, json={}, headers={"X-BFF-Auth": SECRET})
    assert response.status_code == 200
    assert response.text == "upstream"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/collections"),
        ("GET", "/collections/c1"),
        ("HEAD", "/collections/c1"),
        # Item paths are the items filter's business, not this middleware's.
        ("POST", "/collections/c1/items"),
        ("PUT", "/collections/c1/items/i1"),
        ("DELETE", "/collections/c1/items/i1"),
        ("POST", "/collections/c1/bulk_items"),
        ("POST", "/search"),
        # Not a collection path, only similar.
        ("POST", "/collectionsx"),
    ],
)
def test_reads_and_other_paths_pass(method, path):
    response = _stub_client().request(method, path, json={} if method != "HEAD" else None)
    assert response.status_code == 200


def test_the_header_value_is_never_logged(caplog):
    with caplog.at_level("DEBUG"):
        _stub_client().delete("/collections/c1", headers={"X-BFF-Auth": "not-the-secret"})
    assert "not-the-secret" not in caplog.text
    assert "refusing direct collection write" in caplog.text


# --- create_app: wiring and ordering ------------------------------------------

PRIVATE_ENDPOINTS = {
    r"^/collections$": ["POST"],
    r"^/collections/([^/]+)$": ["PUT", "PATCH", "DELETE"],
    r"^/collections/([^/]+)/items$": ["POST"],
    r"^/collections/([^/]+)/items/([^/]+)$": ["PUT", "PATCH", "DELETE"],
    r"^/collections/([^/]+)/bulk_items$": ["POST"],
}


def _settings(*, enforced: bool, **update: Any) -> Settings:
    settings = Settings(
        upstream_url="http://upstream.invalid",
        oidc_discovery_url="http://idp.invalid/.well-known/openid-configuration",
        allowed_jwt_audiences="app-client",
        default_public=True,
        private_endpoints=PRIVATE_ENDPOINTS if enforced else {},
        **(
            {
                "items_filter": {
                    "cls": "stac_higher_proxy_policy:ExternallyWritableItemsFilter",
                    "kwargs": {"bff_shared_secret": SECRET, "set_loader": _no_set},
                },
                "items_filter_path": (
                    r"^(/collections/([^/]+)/(items|bulk_items)(/[^/]+)?$|/search$)"
                ),
            }
            if enforced
            else {}
        ),
    )
    return settings.model_copy(update=update)


def _classes(app) -> list[type]:
    return [m.cls for m in app.user_middleware]


def test_enforced_mode_adds_the_refusal_just_inside_auth():
    classes = _classes(create_app(_settings(enforced=True)))
    auth = classes.index(ClaimAwareEnforceAuthMiddleware)
    # user_middleware[0] is the outermost: the refusal runs right after auth.
    assert classes[auth + 1] is RefuseDirectCollectionWritesMiddleware
    assert classes.count(RefuseDirectCollectionWritesMiddleware) == 1


def test_bypass_mode_has_no_refusal():
    assert RefuseDirectCollectionWritesMiddleware not in _classes(
        create_app(_settings(enforced=False))
    )


def test_the_refusal_uses_the_policys_secret():
    app = create_app(_settings(enforced=True))
    (entry,) = [m for m in app.user_middleware if m.cls is RefuseDirectCollectionWritesMiddleware]
    check = entry.kwargs["is_bff_request"]
    assert check({"x-bff-auth": SECRET}) is True
    assert check({"x-bff-auth": "wrong"}) is False
    assert check({}) is False


@pytest.fixture
def enforced_client(monkeypatch):
    """create_app with the policy, and a signer for tokens it accepts."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    issuer = "http://idp.invalid/realms/test"
    oidc = SimpleNamespace(
        metadata={"issuer": issuer},
        issuer=issuer,
        jwks_client=SimpleNamespace(
            get_signing_key_from_jwt=lambda _token: SimpleNamespace(key=key.public_key())
        ),
    )
    monkeypatch.setattr(ClaimAwareEnforceAuthMiddleware, "oidc_config", property(lambda _: oidc))
    client = TestClient(create_app(_settings(enforced=True)))

    def token(roles: list[str]) -> str:
        return jwt.encode(
            {
                "exp": int(time.time()) + 3600,
                "iss": issuer,
                "aud": "app-client",
                "sub": "u1",
                "realm_access": {"roles": roles},
            },
            key,
            algorithm="RS256",
        )

    return client, token


@pytest.mark.parametrize("roles", [["member"], ["operator"], ["admin"]])
@pytest.mark.parametrize(
    ("method", "path"), [("POST", "/collections"), ("DELETE", "/collections/c1")]
)
def test_any_role_is_refused_a_direct_collection_write(enforced_client, roles, method, path):
    client, token = enforced_client
    response = client.request(
        method, path, json={"id": "c1"}, headers={"Authorization": f"Bearer {token(roles)}"}
    )
    assert response.status_code == 403
    # This middleware's refusal, not upstream's transaction check (same code).
    assert response.json() == {
        "code": "ForbiddenError",
        "description": "Collection writes are accepted only through the STAC Higher app.",
    }


def test_an_anonymous_collection_write_is_still_401(enforced_client):
    client, _ = enforced_client
    assert client.delete("/collections/c1").status_code == 401
    assert client.post("/collections", json={}).status_code == 401
