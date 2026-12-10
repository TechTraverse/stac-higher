# Issue 232: show the catalog's reason in error messages

Tracking: #232

## Finding

`StacApiError.detail` is captured by `stacFetch` but nothing renders it; every
toast and `ErrorState` shows `err.message` = `STAC API error: 400 Bad Request`.

## Design

- `packages/shared/src/lib/stac-api/error-detail.ts`: `formatStacErrorDetail(detail: unknown): string`.
  String -> trimmed; pydantic/FastAPI list -> `field.path: reason` per entry
  (loc minus leading `body`/`query`), max 3 entries then `(+N more)`; object ->
  its `message`/`detail`/`description` string, else compact JSON; absent -> "".
  Every piece is length-capped. Plain text only; never HTML.
- `StacApiError.detail` becomes `unknown`; its constructor appends the formatted
  detail to `message` (`STAC API error: 400 Bad Request: body.id: already exists`),
  so every call site that already shows `err.message` (toasts, `ErrorState`)
  gets it with no per-site change. `.detail` keeps the raw value.
- `stacFetch`: read the body as text once, then try JSON (the old code lost
  non-JSON bodies because `json()` consumed the stream before `text()`).

## Tests (first)

- `app/src/__tests__/stac-error-detail.test.ts`: formatter for string / list /
  object / missing / oversized; `StacApiError` message.
- `app/src/__tests__/stac-error-detail-ui.test.tsx`: 400 with a detail list via
  `stacFetch` rendered in `ErrorState`, and as the sonner toast text.
- `client.test.ts`: non-JSON body reaches `detail`.

## Out of scope

Other per-domain fetch helpers (#235).
