# #215: the enforced proxy refuses direct collection writes

Issue: #215. Rules: `backend-invariants` (catalog writes go through the BFF,
ADR 0008; RBAC + audit; byte deletion), `project-conventions`. No migration,
no contract fixture, no app change.

**Goal:** in auth-enforced mode, a collection write (`POST /collections`,
`PUT`/`PATCH`/`DELETE /collections/{id}`) at the proxy without a valid
`X-BFF-Auth` is refused `403` for every role, so collections are written only
through the app's BFF.

## Findings that shaped the plan (verified on `main` at 2bd07aa)

- `PRIVATE_ENDPOINTS` (`catalog-config.yaml:38`, `compose.auth-enforced.yml`)
  only requires a token for collection writes; `ITEMS_FILTER_PATH` routes only
  item, `bulk_items` and `/search` paths to the policy factory.
- **Why not upstream's collections filter.** stac-auth-proxy 1.4.0 has a
  `COLLECTIONS_FILTER_CLS` seam, but configuring it also filters collection
  reads (query-string filters on `GET /collections`, response validation,
  link rewriting, OpenAPI changes). A write-only middleware is contained.
- `create_app` already edits upstream's middleware list (the claim-aware auth
  swap), so the middleware goes in there, just inside the auth middleware:
  anonymous writes keep upstream's `401`.
- Upstream's own refusals answer `{"code": "ForbiddenError", "description"}`
  with `403`; `match_path` widens rules to ignore case and one trailing slash.
- **Who writes collections at the proxy today:** the app only through the
  BFF (`stacFetch` sends writes to `/api/catalog`), stamping `X-BFF-Auth`;
  the pipeline through pgstac SQL; the demo scripts default to the STAC API
  (`:8082`); e2e writes through the BFF. Only the integration suites write
  directly: `proxy-enforcement` (the two tests that flip, plus clean-up) and
  `proxy-policy` (its fixture collections).

## Changes

1. `services/proxy-policy/src/stac_higher_proxy_policy/collection_writes.py`:
   `RefuseDirectCollectionWritesMiddleware` (pure ASGI; write methods on
   `^/collections(/{id})?/?$`, case-insensitive; `403` without the header).
2. `factory.py`: public `is_bff_request` (the existing constant-time check),
   so the secret has one owner.
3. `app.py`: when the configured items filter is
   `ExternallyWritableItemsFilter` (enforced mode only), insert the
   middleware right after the auth middleware.
4. Tests: `tests/test_collection_writes.py` (middleware alone; `create_app`
   wiring, ordering, end to end with signed tokens).
5. Integration: `proxy-enforcement.test.mjs` asserts the refusal for alice
   and bob and a wrong header, and that BFF-header writes still land;
   `proxy-policy.test.mjs` creates and deletes its fixtures with the header
   and skips without the secret.
6. Docs: ADR 0002 and ADR 0015 amendments, `services/proxy-policy/README.md`,
   `tests/integration/README.md`, `docs/backend.md`, `docs/FEATURES.md`.

## Known limits

- The refusal is tied to the policy factory being configured. An enforced
  deployment without `ITEMS_FILTER_CLS` would keep the old behaviour; the
  helm chart and the compose overlay always configure it.

## Gates

`uv run pytest` and `uv run ruff check .` in `services/proxy-policy`;
`npm run verify`. Lead-only: the integration suites against the enforced
stack (Docker).
