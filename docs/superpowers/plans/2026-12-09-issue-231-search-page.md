# Search page: text filter, catalog switch, paging

Tracking: #231

All three claims were confirmed against `main` (b54babc):

1. `SearchPage.handleSearch` puts the CQL2 text in `params.filter` and
   `filter-lang: "cql2-text"`, and `searchItems` POSTs it. STAC API Filter
   allows only `cql2-json` in a POST body and `cql2-text` in a GET query.
2. `CatalogSelector onChange={setCatalogId}` leaves `selectedCollections`,
   `searchParams` and `selectedItemId` alone; the search key includes the
   catalog URL, so the old params re-run against the new catalog.
3. `limit: 50`, `useQuery` for one page, no `rel="next"` handling, although
   `context.matched` is displayed. There is no infinite query in the codebase
   (#230 loops inside `getCollections`), so this adds the first.

## Design

- **Text filter**: `searchItems` sends a string `filter` as
  `GET /search?...&filter=...&filter-lang=cql2-text` (collections and bbox
  comma-joined, per the STAC API spec). Everything else stays a POST body; an
  object `filter` stays `cql2-json` in a POST. A text filter together with
  `intersects` cannot be sent (no geometry in a GET), so it fails up front
  with a clear message rather than dropping the geometry. The search page
  does not send `intersects` today. A URL that would exceed ~6000 characters
  also fails with a clear message. Conformance is not consulted: external
  catalogs are arbitrary and a missing class is reported by the server's own
  error (#232 surfaces it). `/api/proxy` forwards the full `X-Proxy-Target`
  URL, query string included.
- **Paging**: `useStacSearch` becomes `useInfiniteQuery`. The page param is
  the previous page's `rel="next"` link, never a constructed token. A GET link
  is fetched at its href; a POST link is sent with its `body`, merged over
  the original body when `merge` is true (original body when the link has no
  body). Links outside the catalog's base URL, or POST links not to
  `.../search`, are not followed. The page loads on a "Load more" button, so
  no page cap loop is needed. Footprints use all loaded pages.
- **Catalog switch**: the selector's handler clears collections, the last
  query and the hovered item together with changing the id.
- Date handling is untouched (#268); the error block in `client.ts` is
  untouched (#232).

## Tests

- `search-request.test.ts`: request shapes (text filter GET, JSON POST,
  intersects rejection, GET/POST next links incl. merge).
- `search-page.test.tsx`: text filter reaches the client, catalog switch
  resets, next page appends.
- `e2e/search.spec.ts`: filtered search against the built-in catalog (not
  run by the teammate).
