# Issue 267: proxy responses must not be reusable from the browser cache

Tracking: #267

## Findings (read from the code)

- Every proxied call is `/api/proxy`; the catalog is the `X-Proxy-Target`
  request header. The cache key is the URL, so without `Vary` two catalogs
  share one entry.
- `FORWARDED_RESPONSE_HEADERS` passes the upstream `cache-control`, `etag` and
  `last-modified` through. Nothing says the response depends on the target
  header or on the caller's session; the route's own 401/403/400/413/500 answers
  carry no cache header either.
- Revalidation does not work through the proxy anyway: `FORWARDED_REQUEST_HEADERS`
  is `content-type` and `accept`, so `If-None-Match` / `If-Modified-Since` never
  reach the upstream and a 304 is never produced. A passed-through `etag` only
  invites the browser to revalidate and get a full 200.
- No service worker, no Astro middleware cache header, no helm ingress cache
  config touches `/api/*`. Nothing in the app reads `etag` / `last-modified`
  from proxy responses; TanStack Query is the cache.
- `forwardUpstream` is shared with `/api/catalog/[...path]`. That route handles
  writes only, has a per-path URL, and its allowlist omits `cache-control`
  (POST/PUT/PATCH/DELETE responses are not reusable by HTTP rules). Not the
  same bug; left alone.

## Options

- (a) `private` + `Vary: X-Proxy-Target, Cookie, Authorization`: a fresh entry is
  still served without contacting us, so a cached 200 can mask the 401 after
  sign-out; relies on every cache honouring Vary. Rejected.
- (b) `private, no-cache`: always revalidates, but revalidation is not forwarded
  (see above), so it degrades to a full refetch with extra headers and still
  stores credentialed catalog data on disk. Rejected.
- (c) `no-store`: the response is never stored, so no reuse across targets or
  after sign-out, with one rule and no dependency on Vary handling. Chosen.

## Change

`ALL` becomes a wrapper around the existing handler that sets
`Cache-Control: no-store` on every response, replacing any upstream value, and
the allowlist drops `cache-control`, `etag` and `last-modified`. Applies to
success, upstream errors, redirect refusals and the route's own refusals.

## Tests

Exact headers for: a 200 whose upstream sent `Cache-Control: public,
max-age=3600` and an `ETag`; an upstream 500; a refused redirect; a POST; the
route's own 401 (anonymous), 400, 403 (not registered), 502.
