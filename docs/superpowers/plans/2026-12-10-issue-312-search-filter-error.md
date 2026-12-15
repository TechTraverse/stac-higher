# #312 · Search: a malformed filter shows the catalog's raw 500 JSON — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Tracking:** GitHub #312. Rules: `project-conventions`, `add-stac-endpoint` (client layer: `stacFetch`, `StacApiError`, hooks in `app/src/lib/query/`), `new-test`. No migration, no contract fixture, no API route, no pipeline change.

**Goal:** on Search, a filter the catalog refuses (the issue's `id LIKE`) reads as one sentence, `The filter is invalid: argument of AND must be type boolean, not type text.`, and the request is sent once, not twice. Everywhere else a stac-fastapi `{code, description}` error body shows its `description` instead of raw JSON.

**Architecture:** two layers, each kept to its own knowledge.

1. **Generic reader** (`stacFetch` error block + `formatStacErrorDetail`): learns the stac-fastapi top-level shape `{code, description}`: `description` becomes the detail, `code` is kept on `StacApiError.code`. It says nothing about filters.
2. **Search domain** (`app/src/lib/stac-api/search.ts`): one predicate, `isFilterRejection(err, params)`, decides "this search failed because of its filter". The query hook uses it to skip the retry (`searchRetry`), and the page uses it to word the message (`searchErrorMessage`). One predicate for both, so a message that says "the filter is invalid" and a request that is not retried always go together.

**Tech Stack:** TypeScript, TanStack Query v5 (`useInfiniteQuery`), vitest + Testing Library.

## Findings that shaped the plan (verified on `main` at c4d5bbc)

### F1 · Why the message is raw JSON

`stacFetch` (`app/src/lib/stac-api/client.ts:146-163`) parses the error body and picks

```ts
detail = errorBody?.detail ?? errorBody?.message ?? JSON.stringify(errorBody);
```

The stac-fastapi body `{"code":"DatatypeMismatchError","description":"..."}` has neither `detail` nor `message`, so it is **stringified before the formatter sees it**. `formatStacErrorDetail` (`packages/shared/src/lib/stac-api/error-detail.ts`) then gets a plain string and returns it as is. The formatter already knows `description` (`formatObject` checks `msg`, `message`, `detail`, `description`), but only for an object it receives, which this never is. So the gap is one missing step in the `stacFetch` chain, not in the formatter. stac-fastapi's exception handlers (`stac_fastapi/api/errors.py`) answer every handled exception with `{code: <exception class name>, description: str(exc)}`; the generic `Exception` handler maps a pgstac/asyncpg error such as `DatatypeMismatchError` to 500.

### F2 · Shapes #232 (PR #290, 2e4ca91) already handles, and the tests that pin them

| Body | Result | Pinned by |
|---|---|---|
| `{detail: "text"}` | the text, trimmed | `stac-error-detail.test.ts` "returns a string detail trimmed"; `StacApiError` "does not repeat a detail the message already contains" |
| `{detail: [{loc, msg, type}]}` | `field.path: reason`, max 3, `(+N more)` | `stac-error-detail.test.ts` "formats a validation list…", "handles list entries without loc and bare strings", "bounds the number of entries"; `stac-error-detail-ui.test.tsx` "400 with a detail list" (both tests) |
| `{message: "text"}` | the text | `stac-error-detail.test.ts` "uses a message-like string of an object, else compact JSON" (formatter only; the `stacFetch` chain gets a pin in Task 1) |
| other JSON object | compact JSON | same test (`{code:"E1"}` → `{"code":"E1"}`); `proxy-catalog-client.test.ts` "an upstream 403 without the code stays a plain STAC error"; `stac-client-proxy-signin.test.ts` "leaves other errors untouched" |
| plain-text body | the text | `stac-error-detail-ui.test.tsx` "keeps a plain-text error body" |
| HTML gateway page | dropped | `stac-error-detail-ui.test.tsx` "keeps a gateway's HTML error page out of the message" |
| no body | no suffix | `stac-error-detail.test.ts` "leaves the message alone without detail" |
| long string | capped at 300 | `stac-error-detail.test.ts` "bounds the length of a single huge string" |
| proxy 401 login-required / 403 not-registered | their own messages | `stac-client-proxy-signin.test.ts`, `proxy-catalog-client.test.ts` |

After this change the table gains one row: **`{code, description}` → the description, and `err.code` = the code**. Precedence stays `detail` > `message` > `description` > compact JSON, so every row above is unchanged. All the tests named above must still pass unmodified.

### F3 · Why the request is sent twice

`useStacSearch` (`app/src/lib/query/search.ts:15-26`) sets no `retry`, so it takes the `QueryClient` default (`app/src/lib/query/client.ts:8`): `retryUnlessLoginRequired` (`app/src/lib/stac-api/login-required.ts:54-62`), **one retry for every error** (4xx and 5xx alike) except the proxy's login-required and not-registered refusals. TanStack's default `retryDelay` is 1 s for the first retry, and the page stays in its loading state until the retry fails too. Other hooks that override the default: `useImages(…, { retry: false })` (`DashboardPage.tsx:311`) and `retry: 1` in `ExtensionFields.tsx:53`. Neither is touched.

### F4 · How the page renders the error

`SearchPage.tsx:279-289` renders `ErrorState message={error.message}` when no items loaded; `SearchPage.tsx:313-317` renders the same `error.message` in a `role="alert"` line under loaded items (a failed "Load more"). `searchParams` (the params of the current query key) is in scope in both places. The page only ever sends a text filter (`params.filter` = trimmed string, `filter-lang: cql2-text`, which `searchItems` sends as a `GET`).

## Decisions

### D1 · The reader: add `description` to the chain, keep `code`

`stacFetch` becomes `detail ?? message ?? description ?? JSON.stringify(body)` and records `body.code` (when it is a string) on a new optional `StacApiError.code`. `formatStacErrorDetail` is **not** changed: it is already generic and already handles `description` on objects. Adding `description` explicitly (rather than passing the whole body to the formatter) keeps `err.detail` a string for this shape and leaves every other shape's `detail` exactly as today.

`StacApiError` gains a fourth optional constructor argument, `code?: string`. The eight existing `new StacApiError(...)` call sites pass three or fewer arguments and are unaffected.

### D2 · The retry rule (search only, filter only)

`useStacSearch` gets its own `retry`, `searchRetry(params)`: **no retry when `isFilterRejection(err, params)`; otherwise exactly the app default** (`retryUnlessLoginRequired`, so the proxy refusals keep their no-retry and everything else keeps its one retry).

`isFilterRejection(err, params)` is true only when **all** hold:

- the search carried a filter (`params.filter` is set), and
- `err` is a `StacApiError`, and
- `err.status` is **400 or 422** (the catalog refused the request itself, with or without a body), **or** `err.status` is **500 and `err.code` is set** (the catalog explained the failure with its own error body; this is how stac-fastapi-pgstac answers a filter that parses but cannot run).

Why this and not the broader alternatives:

- **Not "never retry 5xx"**: a 502/503/504 from a gateway, or a 500 without a catalog body (an HTML page, plain text), may be transient; they keep the default one retry.
- **Not "never retry 4xx" app-wide or search-wide**: that changes retry behaviour for every query, or for unfiltered searches, which the issue does not ask for. 401/403/404/408/429 on a filtered search are not filter faults (auth, unknown collection, timeouts, rate limits) and keep the default.
- **Scoped to the hook, not the `QueryClient` default**, so no other query changes.

What it does **not** cover (accepted, stated in the PR):

- A catalog-explained 500 on a filtered search that is **not** the filter's fault (a statement timeout, `QueryCanceledError`; a dropped database connection) is also not retried and is also worded "The filter is invalid: …" with the catalog's own description. The description says what really happened; the user can press **Try Again**. Distinguishing these needs an allow- or deny-list of driver-specific exception names, which is brittle across catalogs (see Open question Q1). Recorded as a `docs/ISSUES.md` entry (Task 4).
- A 400 on a filtered search caused by another parameter (for example an inverted bbox typed by hand) is also worded as a filter fault; the catalog's description, which is included, names the real field.
- An unfiltered search keeps today's behaviour: a 400 or a catalog-explained 500 is still retried once.
- Status-0 errors `searchItems` raises locally (text filter + `intersects`, filter too long) send no request; they are still retried once by the default and keep their own messages. Not in scope.
- A failed "Load more" (`searchNextPage`) uses the same rule and wording, since its params carry the same filter.

### D3 · Where the wording lives

`searchErrorMessage(err, params, fallback)` in `app/src/lib/stac-api/search.ts`, next to `isFilterRejection`. The search module is the one that knows what a filter is; the shared reader stays generic. For a filter rejection it returns `The filter is invalid: <formatStacErrorDetail(err.detail)>.` (a full stop is added unless the reason already ends in `.`, `!`, `?` or `…`); with no reason, `The filter is invalid: the catalog rejected it (HTTP <status>) without giving a reason.` Any other error keeps `err.message` (so every #232 message and the login hint are untouched); a non-`Error` gets the fallback. The page calls it in both error spots (F4).

### D4 · No e2e change

`app/e2e/search.spec.ts` has one test, the happy-path CQL2 filter; **no e2e spec covers the search error path**, and none is added: the component test pins the message and the single request deterministically, while a real pgstac 500 needs the Docker stack. The page and hook change, so a lead re-run of `search.spec.ts` is a cheap, recommended confirmation that the happy path is unaffected, not a requirement.

## Global Constraints

- Work only in the issue worktree, branch `fix/issue-312-search-filter-error`. Do not commit the unrelated `package-lock.json` churn `npm install` leaves in the worktree (`git checkout package-lock.json` before committing if it is modified).
- Shared code is the source of truth: `StacApiError` is in `packages/shared/src/lib/stac-api/types.ts` (`app/src/lib/stac-api/types.ts` is a re-export proxy). Don't fork it.
- No new dependencies. Don't touch any `components/ui/` directory.
- Failing test first in every task; run it and see it fail for the stated reason before writing the implementation.
- Commits `#312: <what>` with the session's attribution trailer.
- Gate: `npm run verify` from the worktree root. Teammates run nothing else: no dev server, no Docker, no e2e, no push.
- Lead-only, for the PR body: optional re-run of `app/e2e/search.spec.ts`; live check on the compose stack: Search → enable CQL2 → `id LIKE` → the sentence is shown and the network panel shows **one** `/search?` request.

## Tasks

### Task 1 · The reader understands `{code, description}`

**Files:** `app/src/__tests__/stac-error-detail.test.ts`, `app/src/__tests__/stac-error-detail-ui.test.tsx`, `packages/shared/src/lib/stac-api/types.ts`, `app/src/lib/stac-api/client.ts`

- [ ] **Step 1: failing tests.** In `stac-error-detail.test.ts`, add to `describe("StacApiError")`:

```ts
  it("keeps the catalog's error code when given one (#312)", () => {
    const err = new StacApiError(
      "STAC API error: 500 Internal Server Error",
      500,
      "bad",
      "DatatypeMismatchError",
    );
    expect(err.code).toBe("DatatypeMismatchError");
    expect(new StacApiError("boom", 0).code).toBeUndefined();
  });
```

In `stac-error-detail-ui.test.tsx`, append (the file already mocks `@/stores/catalogStore` with a built-in catalog and imports `stacFetch` / `StacApiError`):

```tsx
function respond(body: unknown, status: number, statusText: string) {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      new Response(JSON.stringify(body), {
        status,
        statusText,
        headers: { "Content-Type": "application/json" },
      }),
    ),
  );
}

async function caught(): Promise<StacApiError> {
  try {
    await stacFetch("/collections");
  } catch (e) {
    return e as StacApiError;
  }
  throw new Error("expected a throw");
}

describe("stac-fastapi {code, description} body (#312)", () => {
  it("uses the description, not the raw JSON, and keeps the code", async () => {
    respond(
      {
        code: "DatatypeMismatchError",
        description: "argument of AND must be type boolean, not type text",
      },
      500,
      "Internal Server Error",
    );
    const err = await caught();
    expect(err).toBeInstanceOf(StacApiError);
    expect(err.status).toBe(500);
    expect(err.message).toBe(
      "STAC API error: 500 Internal Server Error: argument of AND must be type boolean, not type text",
    );
    expect(err.code).toBe("DatatypeMismatchError");
  });

  it("still prefers detail and message over description", async () => {
    respond({ detail: "Collection not found", code: "NotFoundError" }, 404, "Not Found");
    expect((await caught()).message).toBe(
      "STAC API error: 404 Not Found: Collection not found",
    );
    respond({ message: "nope" }, 400, "Bad Request");
    expect((await caught()).message).toBe("STAC API error: 400 Bad Request: nope");
  });

  it("an object with a code but no explanation stays compact JSON", async () => {
    respond({ code: "E1" }, 500, "Internal Server Error");
    const err = await caught();
    expect(err.message).toBe('STAC API error: 500 Internal Server Error: {"code":"E1"}');
    expect(err.code).toBe("E1");
  });

  it("has no code when the body carries none", async () => {
    respond({ detail: "x" }, 400, "Bad Request");
    expect((await caught()).code).toBeUndefined();
  });
});
```

- [ ] **Step 2: run, expect failures.** `cd app && npx vitest run src/__tests__/stac-error-detail.test.ts src/__tests__/stac-error-detail-ui.test.tsx`. Expected to fail: the new `StacApiError` code test (`code` undefined), "uses the description…" (message ends in the raw JSON, `code` undefined), "…stays compact JSON" (`code` undefined). Expected to pass already (regression pins): "still prefers detail and message…", "has no code…".

- [ ] **Step 3: `StacApiError.code`.** In `packages/shared/src/lib/stac-api/types.ts`, extend the constructor:

```ts
  constructor(
    message: string,
    public status: number,
    public detail?: unknown,
    /** The catalog's machine-readable error code, when its body carried one
     * (stac-fastapi: `{ code, description }`). */
    public code?: string,
  ) {
```

Update the class doc comment to mention `code`.

- [ ] **Step 4: the `stacFetch` chain.** In `app/src/lib/stac-api/client.ts`, error block (lines 143-163):

```ts
    // Read the body once as text, then try JSON: json() would consume the
    // stream and lose a non-JSON body. `detail` stays as sent (string, list,
    // object); StacApiError formats it into the message. `description` is
    // stac-fastapi's own error shape ({ code, description }), which it sends
    // for every handled exception, database errors included (#312).
    let detail: unknown;
    let code: string | undefined;
    const raw = await response.text().catch(() => undefined);
    if (raw) {
      try {
        const errorBody = JSON.parse(raw);
        detail =
          errorBody?.detail ??
          errorBody?.message ??
          errorBody?.description ??
          JSON.stringify(errorBody);
        if (typeof errorBody?.code === "string") code = errorBody.code;
      } catch {
        // A gateway's HTML error page is not an explanation; keep it out of
        // the message.
        if (!/^\s*</.test(raw)) detail = raw;
      }
    }
    throw new StacApiError(
      `STAC API error: ${response.status} ${response.statusText}`,
      response.status,
      detail,
      code,
    );
```

- [ ] **Step 5: run, expect green.** Same command as Step 2, plus the F2 pins: `cd app && npx vitest run src/__tests__/stac-error-detail.test.ts src/__tests__/stac-error-detail-ui.test.tsx src/__tests__/proxy-catalog-client.test.ts src/__tests__/stac-client-proxy-signin.test.ts src/__tests__/stac-client-bff.test.ts`. All pass, none of the existing tests edited.

- [ ] **Step 6: commit** `#312: the error reader uses a stac-fastapi description and keeps its code`.

### Task 2 · The search domain: `isFilterRejection`, `searchErrorMessage`, `searchRetry`

**Files:** `app/src/__tests__/search-filter-error.test.ts` (new), `app/src/lib/stac-api/search.ts`, `app/src/lib/query/search.ts`

- [ ] **Step 1: failing test.** Create `app/src/__tests__/search-filter-error.test.ts`:

```ts
/**
 * #312: a search the catalog rejects because of its filter is not retried and
 * reads as "The filter is invalid: <the catalog's reason>." Everything else
 * keeps the app's default retry and the client's message.
 */
import { describe, it, expect, vi } from "vitest";

vi.mock("@/lib/stac-api/client", () => ({ stacFetch: vi.fn() }));

import { StacApiError } from "@stac-higher/shared";
import { isFilterRejection, searchErrorMessage } from "@/lib/stac-api/search";
import { searchRetry } from "@/lib/query/search";
import { createLoginRequiredError } from "@/lib/stac-api/login-required";
import type { StacSearchBody } from "@/lib/stac-api/types";

const withFilter = {
  limit: 50,
  filter: "id LIKE",
  "filter-lang": "cql2-text",
} as unknown as StacSearchBody;
const noFilter: StacSearchBody = { limit: 50, collections: ["c1"] };

const reason = "argument of AND must be type boolean, not type text";
const pgstac500 = () =>
  new StacApiError(
    "STAC API error: 500 Internal Server Error",
    500,
    reason,
    "DatatypeMismatchError",
  );
const plain = (status: number, text: string, detail?: unknown) =>
  new StacApiError(`STAC API error: ${status} ${text}`, status, detail);

describe("isFilterRejection", () => {
  it("is true for a catalog-explained 500 on a filtered search", () => {
    expect(isFilterRejection(pgstac500(), withFilter)).toBe(true);
  });

  it("is true for a 400 or 422 on a filtered search, with or without a body", () => {
    expect(isFilterRejection(plain(400, "Bad Request", "bad filter"), withFilter)).toBe(true);
    expect(isFilterRejection(plain(400, "Bad Request"), withFilter)).toBe(true);
    expect(isFilterRejection(plain(422, "Unprocessable Entity"), withFilter)).toBe(true);
  });

  it("is false for a 500 the catalog did not explain", () => {
    expect(isFilterRejection(plain(500, "Internal Server Error"), withFilter)).toBe(false);
    expect(isFilterRejection(plain(500, "Internal Server Error", "boom"), withFilter)).toBe(false);
  });

  it("is false for auth, not-found, timeout, rate-limit and gateway statuses", () => {
    for (const s of [401, 403, 404, 408, 429, 502, 503, 504]) {
      expect(isFilterRejection(plain(s, "x"), withFilter)).toBe(false);
    }
  });

  it("is false for a network failure", () => {
    expect(isFilterRejection(new TypeError("Failed to fetch"), withFilter)).toBe(false);
  });

  it("is false without a filter", () => {
    expect(isFilterRejection(pgstac500(), noFilter)).toBe(false);
    expect(isFilterRejection(plain(400, "Bad Request"), noFilter)).toBe(false);
    expect(isFilterRejection(pgstac500(), null)).toBe(false);
  });
});

describe("searchErrorMessage", () => {
  it("says the filter is invalid and gives the catalog's reason", () => {
    expect(searchErrorMessage(pgstac500(), withFilter)).toBe(
      "The filter is invalid: argument of AND must be type boolean, not type text.",
    );
  });

  it("formats a validation list and does not double the full stop", () => {
    const err = plain(400, "Bad Request", [
      { loc: ["query", "filter"], msg: "Invalid CQL2." },
    ]);
    expect(searchErrorMessage(err, withFilter)).toBe(
      "The filter is invalid: filter: Invalid CQL2.",
    );
  });

  it("says so without a reason when the catalog gave none", () => {
    expect(searchErrorMessage(plain(400, "Bad Request"), withFilter)).toBe(
      "The filter is invalid: the catalog rejected it (HTTP 400) without giving a reason.",
    );
  });

  it("leaves every other error's message alone", () => {
    const gateway = plain(502, "Bad Gateway");
    expect(searchErrorMessage(gateway, withFilter)).toBe(gateway.message);
    expect(searchErrorMessage(pgstac500(), noFilter)).toBe(
      "STAC API error: 500 Internal Server Error: argument of AND must be type boolean, not type text",
    );
    expect(searchErrorMessage("weird", withFilter)).toBe("Search failed");
    expect(searchErrorMessage("weird", withFilter, "Loading more results failed")).toBe(
      "Loading more results failed",
    );
  });
});

describe("searchRetry", () => {
  it("does not retry a filter rejection", () => {
    expect(searchRetry(withFilter)(0, pgstac500())).toBe(false);
    expect(searchRetry(withFilter)(0, plain(400, "Bad Request"))).toBe(false);
  });

  it("keeps the app default for everything else: one retry", () => {
    expect(searchRetry(withFilter)(0, plain(503, "Service Unavailable"))).toBe(true);
    expect(searchRetry(withFilter)(1, plain(503, "Service Unavailable"))).toBe(false);
    expect(searchRetry(withFilter)(0, new TypeError("Failed to fetch"))).toBe(true);
    expect(searchRetry(noFilter)(0, pgstac500())).toBe(true);
    expect(searchRetry(noFilter)(0, plain(400, "Bad Request"))).toBe(true);
  });

  it("keeps the default's refusals", () => {
    expect(searchRetry(withFilter)(0, createLoginRequiredError())).toBe(false);
  });
});
```

- [ ] **Step 2: run, expect failure.** `cd app && npx vitest run src/__tests__/search-filter-error.test.ts`: fails, the three exports do not exist.

- [ ] **Step 3: the predicate and the wording.** In `app/src/lib/stac-api/search.ts`, add `import { formatStacErrorDetail } from "@stac-higher/shared";` and, after `isTextFilter`:

```ts
/** Statuses a catalog answers when the request itself is wrong. */
const REQUEST_REJECTED = new Set([400, 422]);

/**
 * True when a search that carried a filter failed because the catalog refused
 * it: a 400/422, or a 500 the catalog explained with its own error body
 * (`code`), which is how stac-fastapi-pgstac answers a filter that parses but
 * cannot run (`id LIKE`). Asking again cannot change the answer (#312). A 500
 * without a catalog code, 408/429, 502/503/504 and network failures are not
 * this: they may be transient.
 */
export function isFilterRejection(
  err: unknown,
  params: StacSearchBody | null | undefined,
): boolean {
  if (!params?.filter) return false;
  if (!(err instanceof StacApiError)) return false;
  if (REQUEST_REJECTED.has(err.status)) return true;
  return err.status === 500 && err.code !== undefined;
}

/**
 * The search page's error line. A filter rejection reads as a sentence about
 * the filter with the catalog's reason; any other error keeps the client's
 * message (#232).
 */
export function searchErrorMessage(
  err: unknown,
  params: StacSearchBody | null | undefined,
  fallback = "Search failed",
): string {
  if (isFilterRejection(err, params)) {
    const e = err as StacApiError;
    const reason = formatStacErrorDetail(e.detail);
    if (!reason) {
      return `The filter is invalid: the catalog rejected it (HTTP ${e.status}) without giving a reason.`;
    }
    return `The filter is invalid: ${/[.!?…]$/.test(reason) ? reason : `${reason}.`}`;
  }
  return err instanceof Error ? err.message : fallback;
}
```

- [ ] **Step 4: the hook's retry.** In `app/src/lib/query/search.ts`:

```ts
import { retryUnlessLoginRequired } from "@/lib/stac-api/login-required";
import {
  isFilterRejection,
  searchItems,
  searchNextPage,
  usableNextLink,
  getLandingPage,
} from "@/lib/stac-api/search";

/**
 * The search query's retry rule: the app default (one retry; none for the
 * proxy's sign-in or not-registered refusals) minus a filter the catalog
 * rejected (#312). Scoped to search, so no other query changes.
 */
export function searchRetry(params: StacSearchBody | null) {
  return (failureCount: number, error: unknown): boolean =>
    !isFilterRejection(error, params) &&
    retryUnlessLoginRequired(failureCount, error);
}
```

and add `retry: searchRetry(params),` to the `useInfiniteQuery` options in `useStacSearch`. `useLandingPage` is not changed.

- [ ] **Step 5: run, expect green.** `cd app && npx vitest run src/__tests__/search-filter-error.test.ts src/__tests__/search-request.test.ts`.

- [ ] **Step 6: commit** `#312: a filter the catalog rejects is not retried and says so`.

### Task 3 · The page shows the sentence and sends the request once

**Files:** `app/src/__tests__/search-page.test.tsx`, `app/src/components/search/SearchPage.tsx`

- [ ] **Step 1: failing test.** In `search-page.test.tsx`, add `import { StacApiError } from "@stac-higher/shared";` next to the `SearchPageComponent` import (the file's `@stac-higher/shared` mock spreads the real module, so the class is the real one), and append to `describe("SearchPage")` as its **last** test. The filter text must be unique in the file: the page uses the singleton `queryClient` (30 s `staleTime`), so a reused key would hit the cache.

```tsx
  it("shows a filter the catalog rejects as a sentence and sends it once (#312)", async () => {
    searchItems.mockRejectedValue(
      new StacApiError(
        "STAC API error: 500 Internal Server Error",
        500,
        "argument of AND must be type boolean, not type text",
        "DatatypeMismatchError",
      ),
    );
    render(<SearchPageComponent />);
    fireEvent.click(screen.getAllByRole("checkbox")[1]); // CQL2 "Enable" (bbox is first)
    fireEvent.change(screen.getByPlaceholderText(/eo:cloud_cover/), {
      target: { value: "id LIKE" },
    });
    fireEvent.click(screen.getByRole("button", { name: /^Search$/ }));
    // The error panel only appears after the last attempt fails, so with a
    // retry this either times out (1 s retry delay) or sees two calls.
    expect(
      await screen.findByText(
        "The filter is invalid: argument of AND must be type boolean, not type text.",
      ),
    ).toBeTruthy();
    expect(searchItems).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/STAC API error/)).toBeNull();
  });
```

- [ ] **Step 2: run, expect failure.** `cd app && npx vitest run src/__tests__/search-page.test.tsx`. With Task 2 done but the page unchanged, it fails on the text (the panel shows `STAC API error: 500 …`) while `toHaveBeenCalledTimes(1)` already holds. To see the retry half fail too, temporarily remove `retry: searchRetry(params)` from the hook and re-run: the panel appears only after a second `searchItems` call (or `findByText` times out). Restore the line.

- [ ] **Step 3: use the wording.** In `SearchPage.tsx`, add `import { searchErrorMessage } from "@/lib/stac-api/search";` and replace both error texts:

```tsx
                <ErrorState
                  message={searchErrorMessage(error, searchParams)}
                  hint={loginHint(error)}
                  action={<SignInAction error={error} />}
                  onRetry={() => refetch()}
                />
```

```tsx
                  {error && (
                    <p role="alert" className="text-xs text-destructive">
                      {searchErrorMessage(error, searchParams, "Loading more results failed")}
                    </p>
                  )}
```

The `onRetry` button stays: a user's explicit **Try Again** still re-sends.

- [ ] **Step 4: run, expect green.** `cd app && npx vitest run src/__tests__/search-page.test.tsx src/__tests__/search-time-range.test.tsx`.

- [ ] **Step 5: commit** `#312: the search page words a rejected filter as a sentence`.

### Task 4 · Record the accepted limit

**File:** `docs/ISSUES.md`

- [ ] Add one entry under "Known limitations / residual risk", after I-201. Number it by the file's rule: `grep -n '^### I-' docs/ISSUES.md`, sort numerically, take the top + 1 (I-202 on `main` at c4d5bbc; re-check, parallel branches take numbers too). Text, roughly: *"A catalog-explained 500 on a filtered search is treated as a filter fault 🟡. Search does not retry a 400/422 or a 500 that carries the catalog's error `code` when the search had a filter, and words it 'The filter is invalid: <description>' (#312). A statement timeout or dropped database connection on a filtered search gets the same treatment; the catalog's description, which is shown, names the real cause, and Try Again re-sends. Telling them apart needs driver-specific exception names. Tracked in: `app/src/lib/stac-api/search.ts` (`isFilterRejection`)."* No `FEATURES.md` change (the Search row stays as it is; #231 and #232 added none).

- [ ] Commit `#312: record the filter-rejection limit`.

### Task 5 · Gates

- [ ] `git checkout package-lock.json` if `npm install` modified it; `git status` shows only the files above.
- [ ] `npm run verify` from the worktree root (app typecheck, build, bundle check, unit tests). Must pass.
- [ ] PR body (lead): `Closes #312`; gates run; the retry rule and its limits from D2; lead-only steps left: optional `app/e2e/search.spec.ts` re-run, the live `id LIKE` check (one request, the sentence shown).

## Open questions for the lead

- **Q1 · Transient catalog 500s on a filtered search.** D2 treats every catalog-explained 500 on a filtered search as a filter fault, so a statement timeout is not retried and is worded "The filter is invalid: canceling statement due to statement timeout." Options: (a) accept it (this plan; Task 4 records it); (b) exclude a small deny-list of codes (`QueryCanceledError`, `ConnectionDoesNotExistError`, `TooManyConnectionsError`, `CannotConnectNowError`), which follows asyncpg naming and so only fits stac-fastapi-pgstac; (c) soften the wording for 500s only ("The catalog could not run the filter: …"), which no longer literally says "invalid" as the issue asks. Recommended: (a).
- **Q2 · The proxy's own `{error}` bodies** (`/api/proxy` 400/413/500 `jsonError`) still show as raw JSON (`STAC API error: 400 Bad Request: {"error":"..."}`), the same class of defect for a shape the reader does not read. Not in #312's scope; adding `error` to the `stacFetch` chain would be a one-line follow-up issue if wanted.
