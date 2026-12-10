# #265: the proxy reaches only registered external catalogs

Tracking: #265. Rules: `backend-invariants` (schema ownership, RBAC + audit,
egress via `safeFetch`, which is not widened), `project-conventions`.
Migration 035 is reserved on the issue.

## Findings (verified on `main` at b54babc)

- `app/src/pages/api/proxy.ts` takes `X-Proxy-Target` and `X-Proxy-Endpoint`
  from the caller and compares them with `startsWith` on the raw strings, so
  it is no gate (`https://a.com.evil.com` passes against `https://a.com`).
- The external-catalog list exists only in the browser (`$catalogs`,
  localStorage). Three client places send through the proxy:
  `stacFetch` (`lib/stac-api/client.ts`), `CatalogManager` Test Connection,
  `StacIndexImportDialog` (fetches `https://stacindex.org/api/catalogs`).
- `safeFetch` follows redirects itself (`fetchFollowingRedirects`, max 5),
  re-checking only that each hop's host is public. A registered catalog that
  redirects elsewhere is followed.

## Design

1. Migration `035_proxy_catalogs`: `stac_higher.proxy_catalogs`
   (`id uuid`, `url text UNIQUE` normalized, `name`, `created_by`,
   `created_at`). Global list.
2. `app/src/lib/proxy/`: `constants.ts` (STAC Index URL, client-safe),
   `catalog-url.ts` (pure: `normalizeCatalogUrl`, `targetInCatalog`),
   `storage.ts` (list / register idempotently / delete, plus a short TTL
   in-process cache of the URLs, dropped on every mutation in the process).
3. Routes `GET/POST /api/proxy-catalogs`, `DELETE /api/proxy-catalogs/[id]`;
   POST and DELETE registered in `permissions.ts` (`proxy_catalog`), so the
   guard role-checks and audits. POST validates: http(s) only, no userinfo,
   query or fragment, no literal private/loopback host (`isPrivateAddress`).
4. Proxy gate: parse the target; match against registered catalogs on origin
   (scheme, host, effective port) and path at a segment boundary; refuse
   userinfo in the target; forward `parsed.href`. `X-Proxy-Endpoint` is no
   longer read. STAC Index list URL: exact URL, GET only. Refusal: 403
   `proxy_target_not_registered`.
5. Redirects: not changed (`safeFetch` semantics stay); documented in
   `docs/ISSUES.md`.
6. Client: `proxyCatalogKeys` + hooks; turning the proxy on (form, import)
   registers the catalog (a 403 from a non-operator shows an
   operator-must-allow message); `stacFetch` and Test Connection turn the new
   403 code into a specific message (the #212 pattern).
7. Docs: `backend.md` route table, `ISSUES.md`, `FEATURES.md`.

## Tests (each written before its behaviour)

Pure URL helpers; migration shape; gate table; routes (401/403/validation/
idempotence); proxy (prefix-trick host, segment boundary, userinfo, `..`,
unregistered, registered, STAC Index GET-only, anonymous 401 header); client
message.
