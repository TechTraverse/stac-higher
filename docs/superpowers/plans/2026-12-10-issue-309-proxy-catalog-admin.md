# #309: operators can list and remove the catalogs registered for the server proxy

Issue: #309 (from #265, PR #294). Rules: `backend-invariants` (RBAC + audit,
schema ownership), `project-conventions` (TanStack Query for server state,
keys from the factory, shared components first, never hand-edit
`components/ui/`), `new-component` (role-gate mutating verbs), `new-test`.
**No migration, no new route, no contract fixture, no new dependency, no new
shadcn primitive.**

**Goal:** on `/catalogs`, a signed-in user sees the catalogs registered for
the server proxy; an operator or admin can remove one after a confirmation
that says the proxy will stop reaching it for everyone. The removal lands in
`audit_log` with the catalog's URL, and the proxy then answers 403
`proxy_target_not_registered` for it.

## Findings that shaped the plan (verified on `main` at c4d5bbc)

- **The API already exists (PR #294).** `GET /api/proxy-catalogs`
  (`app/src/pages/api/proxy-catalogs/index.ts`) lists for any signed-in
  caller (401 anonymous). `DELETE /api/proxy-catalogs/[id]`
  (`.../[id].ts`) removes for operator|admin (in-route `canMutate`, 404 for a
  non-UUID id or a missing row, 200 `{ deleted: true }`). Route tests exist
  in `app/src/__tests__/api-proxy-catalogs.test.ts`. What is missing is any
  client call to DELETE and any screen: `lib/proxy/api.ts` has only
  `listProxyCatalogs` / `registerProxyCatalog`, and `useProxyCatalogs` in
  `lib/proxy/queries.ts` is used nowhere.
- **Registration is operator|admin** (`POST` in-route `canMutate`, plus the
  guard). The table `stac_higher.proxy_catalogs` (migration
  `035_proxy_catalogs`, `lib/db/migrate.ts`) is `id uuid, url text UNIQUE
  (CHECK on shape), name, created_by, created_at`. No `deleted_at`, nothing
  references it.
- **The DELETE is gated and audited by the guard already.**
  `matchGatedRoute` (`lib/authz/permissions.ts`) maps `DELETE
  /api/proxy-catalogs/<id>` to `{ action: "delete", resourceType:
  "proxy_catalog", resourceId: <id> }` (pinned by
  `authz-proxy-catalogs-gate.test.ts`). `applyApiGuard` (`lib/authz/guard.ts`)
  writes one row per attempt: anonymous → 401 + denied row, member → 403 +
  denied row (`insufficient_role`), operator/admin → the route runs and an
  allowed row records `status`. **Gap:** the row carries only the UUID and
  the request path. The row is hard-deleted, and the register row also
  carries only the UUID, so the audit trail cannot say *which URL* was
  removed. The guard already merges a route-supplied `locals.auditDetail`
  beneath its own keys (C-3 pattern: `api/images/[id]/exception.ts`,
  `api/uploads/index.ts`), so the fix is two lines in the route plus
  `RETURNING` in storage. The URL cannot hold credentials
  (`normalizeCatalogUrl` refuses userinfo), so it is safe in `detail`.
- **CSRF is covered with no change.** Astro 7.3.8's origin check
  (`node_modules/astro/dist/core/app/origin-check.js`, on by default; no
  `security` override in `app/astro.config.mjs`) refuses a cross-site unsafe
  request that has no content type or a form content type. `proxyCatalogFetch`
  always sends `Content-Type: application/json`, which a cross-site page can
  only send after a CORS preflight the app never grants. Same as every other
  platform DELETE (`deleteChannel`).
- **The proxy check** (`pages/api/proxy.ts` → `isProxyTargetAllowed`) reads
  `registeredCatalogUrls()` (`lib/proxy/storage.ts`): `SELECT url FROM
  stac_higher.proxy_catalogs` with **no filter**, cached in process for
  `REGISTRY_CACHE_TTL_MS = 15_000`. `deleteProxyCatalog` calls
  `invalidateRegistryCache()` after the `DELETE`, so the pod that served the
  DELETE refuses the catalog on the very next request. Another app pod keeps
  its copy until its TTL runs out: **a removed catalog stays reachable through
  another pod for at most 15 s** (already listed in `docs/ISSUES.md`). A
  failed refresh answers 500, never "allow". Redirect hops are checked with
  the same function, so they see the removal too. Responses carry
  `Cache-Control: no-store` (#267), so no HTTP cache serves an old 200.
  Removal therefore needs **no proxy change**; a test pins it (T3).
- **A removal does not always mean 403.** `targetInCatalog`
  (`lib/proxy/match.ts`) allows a target that lies under *any* registered
  row. With both `https://a.com` and `https://a.com/api` registered,
  removing `https://a.com/api` leaves it reachable through the origin row.
  The confirmation must say so.
- **The browser's own entry after removal is already handled (#265/#269).**
  `stacFetch` turns the 403 code into `createProxyNotRegisteredError()`
  (`PROXY_NOT_REGISTERED_MESSAGE`: "This catalog is not allowed for the
  server proxy. Ask an operator to allow it, or turn off "Proxy through
  server" …"), and `retryUnlessLoginRequired` does not retry it. Test
  Connection in `CatalogManager` shows the same message. No change needed.
- **Re-registration trap.** `CatalogManager.handleEdit` and `handleAdd` call
  `registerCatalogsForProxy` on every save with the proxy on, and the STAC
  Index import does too. An operator who removes a row and later re-saves
  their own browser entry registers it again (with a "Catalog allowed for the
  server proxy" toast). That is the intended way to allow a catalog, so it
  stays; the confirmation mentions it.
- **UI building blocks:** `/catalogs` is `pages/catalogs/index.astro` →
  `CatalogManagerPage` (`components/catalogs/CatalogManager.tsx`), one
  island. `ChannelsCard` (`components/monitoring/`) is the list-with-remove
  pattern (shared `Card`, `EmptyState`, `ErrorState`, `LoadingState`;
  `canAct` from `useAuthMe()`). `IngestFailuresPanel` is the confirm-dialog
  pattern (`Dialog` from `@/components/ui/dialog`, already present). Times
  render through the shared `Timestamp` (#268). `lib/proxy/catalog-url.ts`
  imports `node:net`; the browser must import `targetInCatalog` from
  `lib/proxy/match.ts`, which has no imports.
- **Audit visibility (existing rule, not changed here):** `/api/audit` shows
  an operator only rows whose `actor_groups` overlap their own groups; admins
  see all. A removal by alice (`earth-observation`) is visible to carol
  (admin), not to an operator in another group.

## Decisions

1. **Routes and roles: keep the existing two.**
   - List: `GET /api/proxy-catalogs`, any signed-in caller (unchanged). It
     cannot be narrowed to operator+: `ensureProxyRegistration` reads it for
     every user who saves a catalog with the proxy on, and a member's 403
     there would turn "already allowed, nothing to do" into a "Could not
     allow the catalog" error toast. It discloses nothing the proxy itself
     does not (200 vs 403 per URL). The UI does not show `created_by`.
   - Remove: `DELETE /api/proxy-catalogs/[id]`, **operator|admin**, the same
     roles that may register (so it is exactly as strict), checked by the
     guard and again in-route. Audited by the guard as `delete
     proxy_catalog <id>`; this plan adds `detail.url` / `detail.name`.
2. **Hard delete, no migration.** The table has no `deleted_at`, the proxy's
   `SELECT url` has no filter, and `url` is `UNIQUE` with `ON CONFLICT (url)
   DO NOTHING` on register: a soft-deleted row would block re-registering the
   same URL (the POST would return the dead row) unless three queries and the
   constraint changed. History belongs in the append-only `audit_log`, which
   with this plan names the URL.
3. **Proxy: no change.** Removal takes effect at once on the pod that served
   the DELETE and within 15 s on any other pod (existing TTL).
4. **UI: a "Server proxy catalogs" card on `/catalogs`**, below the browser's
   own catalog list, in a new app component
   `components/catalogs/ProxyCatalogsCard.tsx` (page-specific, so app, not
   shared). Shown to any authenticated identity (read-only for members, per
   `new-component`); hidden when signed out (the GET would 401). Remove is
   per row, operator|admin only, behind a `Dialog` confirmation.
5. **Removing a catalog from the browser's own list does not touch the
   server row**, and removing a server row does not touch any browser's list.
   The server list is global; one user's local clean-up must not revoke it
   for everyone. The browser entry then shows the existing not-registered
   message.
6. **State:** TanStack Query only. `useProxyCatalogs` (existing,
   `proxyCatalogKeys.list()`); new `useDeleteProxyCatalog` invalidates
   `proxyCatalogKeys.all()` `onSettled` (also after a 404, when someone else
   removed it first). No store.
7. **`REGISTRY_CACHE_TTL_MS` moves to `lib/proxy/constants.ts`** (the
   client-safe module) so the confirmation can state the bound; `storage.ts`
   re-exports it so existing imports keep working.

## Architecture

```
/catalogs  CatalogManagerPage (island)
  ├─ browser list ($catalogs, localStorage)          unchanged
  └─ ProxyCatalogsCard  (identity != null)            NEW
       useProxyCatalogs()        GET  /api/proxy-catalogs
       useDeleteProxyCatalog()   DELETE /api/proxy-catalogs/:id
                                   ├─ guard: operator|admin, audit row
                                   └─ route: deleteProxyCatalog → RETURNING url, name
                                             → locals.auditDetail, cache dropped
/api/proxy  registeredCatalogUrls() (15 s cache) → 403 proxy_target_not_registered
```

## Global constraints

- Work only in this worktree; `npm install` at its root first.
- Tests before code in every task; run the named test and see it fail for
  the stated reason before implementing.
- Never edit `app/src/components/ui/` or `packages/shared/src/components/ui/`
  (a hook blocks it). Nothing new is needed from shadcn.
- Import `targetInCatalog` in browser code from `@/lib/proxy/match`, never
  from `@/lib/proxy/catalog-url` (`node:net`).
- Teammate scope: `npm run verify` only. No dev server, no Docker, no e2e
  run, no push.

## Tasks

### T1. Storage returns the removed row; the TTL constant becomes client-safe

Files: `app/src/lib/proxy/storage.ts`, `app/src/lib/proxy/constants.ts`,
test `app/src/__tests__/proxy-catalogs-storage.test.ts`.

- [ ] **Failing test.** Append to `proxy-catalogs-storage.test.ts`:

```ts
describe("deleteProxyCatalog (#309)", () => {
  it("returns the removed row's URL and name for the audit row", async () => {
    queryMock.mockResolvedValueOnce({
      rows: [{ url: "https://a.com", name: "A" }],
      rowCount: 1,
    });
    expect(await deleteProxyCatalog("id")).toEqual({ url: "https://a.com", name: "A" });
    expect(queryMock.mock.calls[0][0]).toContain("RETURNING url, name");
    expect(queryMock.mock.calls[0][1]).toEqual(["id"]);
  });

  it("returns null when the row was already gone, and still drops the cache", async () => {
    queryMock.mockResolvedValueOnce({ rows: [{ url: "https://a.com" }] });
    await registeredCatalogUrls(1);
    queryMock.mockResolvedValueOnce({ rows: [], rowCount: 0 });
    expect(await deleteProxyCatalog("gone")).toBeNull();
    queryMock.mockResolvedValueOnce({ rows: [] });
    expect(await registeredCatalogUrls(2)).toEqual([]);
  });
});
```

  And append to `app/src/__tests__/proxy-catalog-url.test.ts` (the pure,
  client-safe proxy helpers):

```ts
import { REGISTRY_CACHE_TTL_MS } from "@/lib/proxy/constants";
it("exposes the registry cache TTL to the browser bundle", () => {
  expect(REGISTRY_CACHE_TTL_MS).toBe(15_000);
});
```

  Run `cd app && npx vitest run --project unit src/__tests__/proxy-catalogs-storage.test.ts`:
  fails (`true` instead of the row; no `RETURNING`).
- [ ] **Implement.** `constants.ts`: add
  `export const REGISTRY_CACHE_TTL_MS = 15_000;` with a comment that the
  confirmation dialog quotes it. `storage.ts`: import it from `./constants`,
  `export { REGISTRY_CACHE_TTL_MS }`, delete the local constant, and:

```ts
/** The removed row's URL and name (for the audit row), or null when it was
 * already gone. Drops this process's registry cache either way. */
export async function deleteProxyCatalog(
  id: string,
): Promise<{ url: string; name: string | null } | null> {
  await runMigrations();
  const result = await query<{ url: string; name: string | null }>(
    `DELETE FROM stac_higher.proxy_catalogs WHERE id = $1 RETURNING url, name`,
    [id],
  );
  invalidateRegistryCache();
  return result.rows[0] ?? null;
}
```

  Update the module header ("every register/delete in THIS process drops
  it") only if wording changes. Re-run: passes, including the existing
  "register and delete drop the cache" test.

### T2. The DELETE route names the removed catalog in its audit row

Files: `app/src/pages/api/proxy-catalogs/[id].ts`; tests
`app/src/__tests__/api-proxy-catalogs.test.ts`,
`app/src/__tests__/authz-proxy-catalogs-gate.test.ts`.

- [ ] **Failing route tests.** In `api-proxy-catalogs.test.ts`, change the
  default in `beforeEach` to
  `mockDelete.mockReset().mockResolvedValue({ url: cat.url, name: cat.name });`
  and replace the `DELETE` describe with:

```ts
describe("DELETE /api/proxy-catalogs/[id]", () => {
  async function remove(auth: AuthContext, id = ID) {
    const locals: { auth: AuthContext; auditDetail?: Record<string, unknown> } = { auth };
    const url = new URL(`http://localhost:4321/api/proxy-catalogs/${id}`);
    const res = await DELETE({
      url,
      locals,
      params: { id },
      request: new Request(url, { method: "DELETE" }),
    } as never);
    return { res, locals };
  }

  it("401s anonymous and 403s a member; removes nothing", async () => {
    expect((await remove(anon)).res.status).toBe(401);
    const { res, locals } = await remove(authed(["member"]));
    expect(res.status).toBe(403);
    expect((await res.json()).code).toBe("forbidden");
    expect(mockDelete).not.toHaveBeenCalled();
    expect(locals.auditDetail).toBeUndefined();
  });

  it.each<CanonicalRole>(["operator", "admin"])(
    "removes for %s and hands the URL and name to the audit row",
    async (role) => {
      const { res, locals } = await remove(authed([role]));
      expect(res.status).toBe(200);
      expect(await res.json()).toEqual({ deleted: true });
      expect(mockDelete).toHaveBeenCalledWith(ID);
      expect(locals.auditDetail).toEqual({ url: cat.url, name: cat.name });
    },
  );

  it("404s a malformed id without touching storage", async () => {
    const { res } = await remove(authed(["operator"]), "x");
    expect(res.status).toBe(404);
    expect(mockDelete).not.toHaveBeenCalled();
  });

  it("404s a row that is already gone, with no audit detail", async () => {
    mockDelete.mockResolvedValue(null);
    const { res, locals } = await remove(authed(["admin"]));
    expect(res.status).toBe(404);
    expect(await res.json()).toEqual({ error: "Catalog not found" });
    expect(locals.auditDetail).toBeUndefined();
  });

  it("500s with the error when storage fails", async () => {
    mockDelete.mockRejectedValue(new Error("db down"));
    const { res } = await remove(authed(["operator"]));
    expect(res.status).toBe(500);
    expect((await res.json()).error).toBe("db down");
  });
});
```

- [ ] **Guard tests** (pass already except the `url` assertion; they pin the
  "audited" half of the done-when). Append to
  `authz-proxy-catalogs-gate.test.ts` (keep its `// @vitest-environment node`):

```ts
import { vi, beforeEach } from "vitest";
vi.mock("@/lib/audit/log", () => ({ writeAudit: vi.fn(async () => true) }));
import { writeAudit } from "@/lib/audit/log";
import { applyApiGuard, type GuardContext } from "@/lib/authz/guard";
import type { AuthContext, CanonicalRole } from "@/lib/auth/types";

const audit = vi.mocked(writeAudit);

function removal(auth: AuthContext): GuardContext {
  const url = new URL(`http://localhost:4321/api/proxy-catalogs/${ID}`);
  return { request: new Request(url, { method: "DELETE" }), url, locals: { auth } };
}
const as = (roles: CanonicalRole[]): AuthContext => ({
  authenticated: true,
  mode: "oidc",
  identity: { sub: "op-1", email: null, name: null, groups: ["earth-observation"], roles },
});
const routeAnswer = (ctx: GuardContext, status: number) =>
  vi.fn(async () => {
    if (status === 200) {
      ctx.locals.auditDetail = { url: "https://stac.example.org/api", name: "Example" };
    }
    return new Response(JSON.stringify(status === 200 ? { deleted: true } : { error: "Catalog not found" }), {
      status,
      headers: { "Content-Type": "application/json" },
    });
  });

describe("removing a proxy catalog is audited (#309)", () => {
  beforeEach(() => audit.mockClear());

  it.each<CanonicalRole>(["operator", "admin"])("records a %s's removal with the URL", async (role) => {
    const ctx = removal(as([role]));
    const res = await applyApiGuard(ctx, routeAnswer(ctx, 200));
    expect(res.status).toBe(200);
    expect(audit).toHaveBeenCalledTimes(1);
    expect(audit.mock.calls[0][0]).toMatchObject({
      actor: "op-1",
      action: "delete",
      resourceType: "proxy_catalog",
      resourceId: ID,
      detail: {
        method: "DELETE",
        path: `/api/proxy-catalogs/${ID}`,
        url: "https://stac.example.org/api",
        name: "Example",
        outcome: "allowed",
        status: 200,
      },
    });
  });

  it("records a member's attempt as denied and never runs the route", async () => {
    const ctx = removal(as(["member"]));
    const next = routeAnswer(ctx, 200);
    expect((await applyApiGuard(ctx, next)).status).toBe(403);
    expect(next).not.toHaveBeenCalled();
    expect(audit.mock.calls[0][0]).toMatchObject({
      action: "delete",
      resourceType: "proxy_catalog",
      resourceId: ID,
      detail: { outcome: "denied", reason: "insufficient_role" },
    });
  });

  it("records an anonymous attempt as denied", async () => {
    const ctx = removal({ authenticated: false, mode: "oidc", identity: null });
    expect((await applyApiGuard(ctx, routeAnswer(ctx, 200))).status).toBe(401);
    expect(audit.mock.calls[0][0]).toMatchObject({
      actor: "anonymous",
      detail: { outcome: "denied", reason: "unauthenticated" },
    });
  });

  it("records a removal of a missing row as allowed with status 404", async () => {
    const ctx = removal(as(["operator"]));
    await applyApiGuard(ctx, routeAnswer(ctx, 404));
    expect(audit.mock.calls[0][0].detail).toMatchObject({ outcome: "allowed", status: 404 });
    expect(audit.mock.calls[0][0].detail).not.toHaveProperty("url");
  });
});
```

  (Merge the new imports into the file's existing import lines.) Run both
  files: the route tests fail on `auditDetail` and on the `null` 404 path.
- [ ] **Implement** in `[id].ts`:

```ts
    const removed = await deleteProxyCatalog(params.id);
    if (!removed) return jsonResponse(404, { error: "Catalog not found" });
    // #309: the row is gone after this, so the audit row is the only record
    // of which catalog was removed. The URL never carries credentials
    // (normalizeCatalogUrl refuses userinfo).
    locals.auditDetail = { url: removed.url, name: removed.name };
    return jsonResponse(200, { deleted: true });
```

  Destructure `locals` (already) from the context. Update the header comment
  ("audited with the removed URL"). Re-run: passes.

### T3. A removed catalog is refused by the proxy (pin the done-when)

File: new `app/src/__tests__/proxy-catalog-removal.test.ts`. Real storage,
real DELETE route, real proxy route; only the database is faked. The 403
half already holds on `main`; the `auditDetail` assertion fails until T2.

```ts
// @vitest-environment node
/**
 * #309: a catalog removed from the registry is refused by /api/proxy: at once
 * in the process that served the DELETE, and within the registry cache TTL in
 * any other. Real storage, DELETE route and proxy route; only SQL is faked.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

type Row = { id: string; url: string; name: string | null };
const db = vi.hoisted(() => ({ rows: [] as Row[] }));

vi.mock("@/lib/db/connection", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/db/connection")>()),
  query: vi.fn(async (sql: string, params: unknown[] = []) => {
    if (/SELECT url FROM stac_higher\.proxy_catalogs/.test(sql)) {
      return { rows: db.rows.map(({ url }) => ({ url })), rowCount: db.rows.length };
    }
    if (/DELETE FROM stac_higher\.proxy_catalogs/.test(sql)) {
      const i = db.rows.findIndex((r) => r.id === params[0]);
      const gone = i >= 0 ? db.rows.splice(i, 1) : [];
      return { rows: gone.map(({ url, name }) => ({ url, name })), rowCount: gone.length };
    }
    throw new Error(`unexpected SQL in test: ${sql}`);
  }),
}));
vi.mock("@/lib/db/migrate", () => ({ runMigrations: vi.fn(async () => {}) }));

import { ALL as proxy } from "@/pages/api/proxy";
import { DELETE } from "@/pages/api/proxy-catalogs/[id]";
import { REGISTRY_CACHE_TTL_MS, invalidateRegistryCache } from "@/lib/proxy/storage";

const ID = "3a9f1c2e-0000-4000-8000-0000000000d1";
const ROOT_ID = "3a9f1c2e-0000-4000-8000-0000000000d2";
const CATALOG = "https://stac.example.org/api";
const OPERATOR = {
  authenticated: true,
  mode: "oidc",
  identity: { sub: "op-1", email: null, name: null, groups: [], roles: ["operator"] },
};
const MEMBER = {
  authenticated: true,
  mode: "oidc",
  identity: { sub: "m-1", email: null, name: null, groups: [], roles: ["member"] },
};

const mockFetch = vi.fn();
vi.stubGlobal("fetch", mockFetch);

const browse = () =>
  proxy({
    request: new Request("http://localhost:4321/api/proxy", {
      headers: { "X-Proxy-Target": `${CATALOG}/collections` },
    }),
    locals: { auth: MEMBER },
  } as never);

async function remove(id: string) {
  const locals: Record<string, unknown> = { auth: OPERATOR };
  const res = await DELETE({
    params: { id },
    locals,
    request: new Request(`http://localhost:4321/api/proxy-catalogs/${id}`, { method: "DELETE" }),
  } as never);
  return { res, locals };
}

async function expectRefused(res: Response) {
  expect(res.status).toBe(403);
  expect((await res.json()).code).toBe("proxy_target_not_registered");
}

beforeEach(() => {
  invalidateRegistryCache();
  db.rows = [{ id: ID, url: CATALOG, name: "Example" }];
  mockFetch.mockReset().mockImplementation(async () => new Response("{}", { status: 200 }));
  vi.stubEnv("SAFE_FETCH_ALLOW_HOSTS", "stac.example.org");
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllEnvs();
});

describe("a removed proxy catalog (#309)", () => {
  it("is refused at once after removal through the route, with nothing fetched", async () => {
    expect((await browse()).status).toBe(200); // fills this process's cache
    const { res, locals } = await remove(ID);
    expect(res.status).toBe(200);
    expect(locals.auditDetail).toEqual({ url: CATALOG, name: "Example" });
    mockFetch.mockClear();
    await expectRefused(await browse());
    expect(mockFetch).not.toHaveBeenCalled();
  });

  it("removed by another process, is refused here once the cache TTL has passed", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    const t0 = Date.parse("2026-12-10T12:00:00Z");
    vi.setSystemTime(t0);
    expect((await browse()).status).toBe(200);
    db.rows = []; // deleted by another pod: this process's cache is not dropped
    expect((await browse()).status).toBe(200); // the documented bound
    vi.setSystemTime(t0 + REGISTRY_CACHE_TTL_MS + 1);
    await expectRefused(await browse());
  });

  it("stays reachable while another registration still covers it", async () => {
    db.rows.push({ id: ROOT_ID, url: "https://stac.example.org", name: null });
    expect((await remove(ID)).res.status).toBe(200);
    expect((await browse()).status).toBe(200);
  });
});
```

- [ ] Run it; after T1 + T2 all three pass. If an import needs another
  export from `@/lib/db/connection`, the `importOriginal` spread already
  supplies it (nothing connects at import time).

### T4. Client delete call and mutation hook

Files: `app/src/lib/proxy/api.ts`, `app/src/lib/proxy/queries.ts`; test new
`app/src/__tests__/proxy-catalog-queries.test.tsx`.

- [ ] **Failing test:**

```tsx
/** #309: the client DELETE for a registered proxy catalog and its hook. */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { renderHook, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { proxyCatalogKeys } from "@/lib/query/keys";
import { ProxyCatalogApiError, deleteProxyCatalog } from "@/lib/proxy/api";
import { useDeleteProxyCatalog } from "@/lib/proxy/queries";

const fetchMock = vi.fn();
vi.stubGlobal("fetch", fetchMock);

const ID = "3a9f1c2e-0000-4000-8000-0000000000d1";
const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

function setup() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { invalidate, wrapper };
}

beforeEach(() => fetchMock.mockReset());

describe("deleteProxyCatalog (client)", () => {
  it("sends DELETE to the row, same-origin, as JSON", async () => {
    fetchMock.mockResolvedValue(json(200, { deleted: true }));
    await deleteProxyCatalog(ID);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(`/api/proxy-catalogs/${ID}`);
    expect(init).toMatchObject({ method: "DELETE", credentials: "same-origin" });
    expect(init.headers["Content-Type"]).toBe("application/json");
  });

  it("throws ProxyCatalogApiError with the server's status and message", async () => {
    fetchMock.mockResolvedValue(json(404, { error: "Catalog not found" }));
    const err = await deleteProxyCatalog(ID).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ProxyCatalogApiError);
    expect((err as ProxyCatalogApiError).status).toBe(404);
    expect((err as ProxyCatalogApiError).message).toBe("Catalog not found");
  });
});

describe("useDeleteProxyCatalog", () => {
  it.each([
    [200, { deleted: true }],
    [404, { error: "Catalog not found" }],
  ])("refreshes the list after a %s", async (status, body) => {
    fetchMock.mockResolvedValue(json(status, body));
    const { invalidate, wrapper } = setup();
    const { result } = renderHook(() => useDeleteProxyCatalog(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync(ID).catch(() => {});
    });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: proxyCatalogKeys.all() });
  });
});
```

  Fails: `deleteProxyCatalog` / `useDeleteProxyCatalog` not exported.
- [ ] **Implement.** `api.ts`:

```ts
export async function deleteProxyCatalog(id: string): Promise<void> {
  await proxyCatalogFetch<{ deleted: boolean }>(`/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}
```

  `queries.ts` (import `deleteProxyCatalog` from `./api`):

```ts
/** Remove a registered catalog (#309). The list is refreshed after a 404 too:
 * someone else removed it first. */
export function useDeleteProxyCatalog() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: deleteProxyCatalog,
    onSettled: () => qc.invalidateQueries({ queryKey: proxyCatalogKeys.all() }),
  });
}
```

### T5. `ProxyCatalogsCard`

File: new `app/src/components/catalogs/ProxyCatalogsCard.tsx`; test new
`app/src/__tests__/proxy-catalogs-card.test.tsx`.

- [ ] **Failing test:**

```tsx
/**
 * #309: the server-proxy catalog list on /catalogs: rows, read-only for
 * members, remove behind a confirmation that says it affects everyone.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, within } from "@testing-library/react";
import type { ProxyCatalog } from "@/lib/proxy/types";

const { useProxyCatalogsMock, deleteMutate } = vi.hoisted(() => ({
  useProxyCatalogsMock: vi.fn(),
  deleteMutate: vi.fn(),
}));
vi.mock("@/lib/proxy/queries", () => ({
  useProxyCatalogs: () => useProxyCatalogsMock(),
  useDeleteProxyCatalog: () => ({ mutate: deleteMutate, isPending: false }),
}));

import { ProxyCatalogsCard } from "@/components/catalogs/ProxyCatalogsCard";

const row = (n: number, url: string, name: string | null): ProxyCatalog => ({
  id: `3a9f1c2e-0000-4000-8000-0000000000d${n}`,
  url,
  name,
  created_by: "op-1",
  created_at: "2026-12-09T10:00:00.000Z",
});
const API = row(1, "https://stac.example.org/api", "Example API");
const ROOT = row(2, "https://stac.example.org", "Example root");
const OTHER = row(3, "https://planetarycomputer.example.com/api/stac/v1", "Other");

const loaded = (data: ProxyCatalog[]) => ({
  data,
  isLoading: false,
  isError: false,
  error: null,
  refetch: vi.fn(),
});

function openRemove(c: ProxyCatalog) {
  fireEvent.click(screen.getByRole("button", { name: `Remove ${c.url} from the server proxy` }));
  return screen.getByRole("dialog");
}

beforeEach(() => {
  useProxyCatalogsMock.mockReset();
  deleteMutate.mockReset();
});

describe("ProxyCatalogsCard", () => {
  it("lists every registered catalog with name, URL and registration time", () => {
    useProxyCatalogsMock.mockReturnValue(loaded([API, OTHER]));
    render(<ProxyCatalogsCard canAct />);
    const r = screen.getByTestId(`proxy-catalog-row-${API.id}`);
    expect(within(r).getByText("Example API")).toBeInTheDocument();
    expect(within(r).getByText(API.url)).toBeInTheDocument();
    expect(within(r).getByText("2026-12-09 10:00 UTC")).toBeInTheDocument();
    expect(screen.getByTestId(`proxy-catalog-row-${OTHER.id}`)).toBeInTheDocument();
  });

  it("is read-only for a member", () => {
    useProxyCatalogsMock.mockReturnValue(loaded([API]));
    render(<ProxyCatalogsCard canAct={false} />);
    expect(screen.queryByRole("button", { name: /Remove/ })).toBeNull();
  });

  it("removes only after a confirmation that says it affects everyone", () => {
    useProxyCatalogsMock.mockReturnValue(loaded([API, OTHER]));
    render(<ProxyCatalogsCard canAct />);
    const dialog = openRemove(API);
    expect(deleteMutate).not.toHaveBeenCalled();
    expect(
      within(dialog).getByText(/stop reaching https:\/\/stac\.example\.org\/api for everyone/),
    ).toBeInTheDocument();
    expect(within(dialog).getByText(/within 15 seconds/)).toBeInTheDocument();
    expect(within(dialog).queryByTestId("proxy-catalog-still-covered")).toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove" }));
    expect(deleteMutate).toHaveBeenCalledTimes(1);
    expect(deleteMutate.mock.calls[0]![0]).toBe(API.id);
  });

  it("Cancel keeps the catalog", () => {
    useProxyCatalogsMock.mockReturnValue(loaded([API]));
    render(<ProxyCatalogsCard canAct />);
    fireEvent.click(within(openRemove(API)).getByRole("button", { name: "Cancel" }));
    expect(deleteMutate).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("warns when another registration still covers the catalog", () => {
    useProxyCatalogsMock.mockReturnValue(loaded([API, ROOT]));
    render(<ProxyCatalogsCard canAct />);
    const note = within(openRemove(API)).getByTestId("proxy-catalog-still-covered");
    expect(note).toHaveTextContent("https://stac.example.org");
  });

  it("shows an empty state", () => {
    useProxyCatalogsMock.mockReturnValue(loaded([]));
    render(<ProxyCatalogsCard canAct />);
    expect(screen.getByText("No catalogs registered for the server proxy")).toBeInTheDocument();
  });

  it("shows a load error with a retry", () => {
    const refetch = vi.fn();
    useProxyCatalogsMock.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      error: new Error("db down"),
      refetch,
    });
    render(<ProxyCatalogsCard canAct />);
    expect(screen.getByText("db down")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Try Again/ }));
    expect(refetch).toHaveBeenCalled();
  });
});
```

- [ ] **Implement** (shape; keep the dialog sentence as plain interpolated
  text in one element, no `<code>`, so `getByText` matches it):

```tsx
/**
 * /catalogs: the catalogs the server proxy may reach (#309). Unlike the list
 * above it (this browser's localStorage), this one is held on the server
 * (#265) and shared by everyone. Signed-in users see it; operators and admins
 * remove rows (the guard and the route enforce that regardless).
 */
import { useState } from "react";
import {
  Button, Card, CardContent, CardDescription, CardHeader, CardTitle,
  EmptyState, ErrorState, LoadingState, Timestamp,
} from "@stac-higher/shared";
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Server, Trash2 } from "lucide-react";
import { toast } from "sonner";
import { ProxyCatalogApiError } from "@/lib/proxy/api";
import { REGISTRY_CACHE_TTL_MS } from "@/lib/proxy/constants";
import { targetInCatalog } from "@/lib/proxy/match"; // client-safe; not catalog-url.ts
import { useDeleteProxyCatalog, useProxyCatalogs } from "@/lib/proxy/queries";
import type { ProxyCatalog } from "@/lib/proxy/types";

/** Other registrations that still cover `c` after it is removed. */
function stillCoveredBy(c: ProxyCatalog, all: ProxyCatalog[]): ProxyCatalog[] {
  let url: URL;
  try { url = new URL(c.url); } catch { return []; }
  return all.filter((o) => o.id !== c.id && targetInCatalog(url, o.url));
}
```

  Body, following `ChannelsCard`:
  - `Card data-testid="proxy-catalogs-card"`; title "Server proxy catalogs"
    (`Server` icon); description: *Catalogs anyone signed in can browse with
    "Proxy through server" on. This list is kept on the server and shared by
    everyone; the list above is only in this browser.*
  - Loading → `LoadingState`; error → `ErrorState message onRetry={refetch}`;
    empty → `EmptyState icon={Server} title="No catalogs registered for the
    server proxy" description="An operator registers one by saving a catalog
    with "Proxy through server" on."`.
  - Rows: `<ul>` of `<li data-testid={`proxy-catalog-row-${c.id}`}>` with
    `c.name ?? c.url` (medium), `c.url` (mono, muted, `break-all`),
    "Registered <Timestamp value={c.created_at} precision="minute" />".
    When `canAct`: ghost `Button` with `aria-label={`Remove ${c.url} from
    the server proxy`}` and `Trash2`, which sets the dialog target.
  - Dialog (`open={!!target}`): title "Remove from the server proxy?";
    `DialogDescription` text: *The server proxy will stop reaching {url} for
    everyone. Anyone browsing it with "Proxy through server" on will see
    "not allowed for the server proxy" until an operator registers it again;
    saving a catalog with that setting on registers it again. Catalogs saved
    in browsers are not changed. This server stops at once, any other within
    {REGISTRY_CACHE_TTL_MS / 1000} seconds.* When `stillCoveredBy` is
    non-empty, a `<p data-testid="proxy-catalog-still-covered">` reads
    *{url} stays reachable through {others' URLs joined}, which is also
    registered.* Footer: outline **Cancel**; destructive **Remove**
    (`disabled={del.isPending}`).
  - Confirm: `del.mutate(target.id, { onSuccess: toast.success("Removed
    <label> from the server proxy"), onError: a `ProxyCatalogApiError` with
    status 404 → `toast.info("<label> was already removed")`, else
    `toast.error(`Remove failed: ${err.message}`)` })`, then close the
    dialog. `<label>` is `name ?? url`.

### T6. Mount the card on `/catalogs`

File: `app/src/components/catalogs/CatalogManager.tsx`; test new
`app/src/__tests__/catalog-manager-proxy-card.test.tsx`.

- [ ] **Failing test:**

```tsx
/** #309: /catalogs shows the server-proxy list to signed-in users only;
 * remove rights follow the operator/admin role. */
import { describe, it, expect, vi, beforeAll } from "vitest";
import { render, screen } from "@testing-library/react";
import { atom } from "nanostores";

const auth = vi.hoisted(() => ({ value: null as unknown }));

vi.mock("@/components/layout/AppShell", async () => {
  const { QueryProvider } = await import("@/components/layout/QueryProvider");
  return {
    AppShell: ({ children }: { children: React.ReactNode }) => (
      <QueryProvider>{children}</QueryProvider>
    ),
  };
});
vi.mock("@/lib/query/auth", () => ({ useAuthMe: () => ({ data: auth.value }) }));
vi.mock("@/stores/catalogStore", () => ({
  $catalogs: atom([]),
  $builtInCatalog: atom(null),
  addCatalog: vi.fn(),
  updateCatalog: vi.fn(),
  removeCatalog: vi.fn(),
}));
vi.mock("@/components/catalogs/StacIndexImportDialog", () => ({
  StacIndexImportDialog: () => null,
}));
vi.mock("@/components/catalogs/ProxyCatalogsCard", () => ({
  ProxyCatalogsCard: ({ canAct }: { canAct: boolean }) => (
    <div data-testid="proxy-catalogs-card" data-can-act={String(canAct)} />
  ),
}));

import { CatalogManagerPage } from "@/components/catalogs/CatalogManager";

beforeAll(() => {
  window.matchMedia =
    window.matchMedia ||
    ((() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() })) as unknown as typeof window.matchMedia);
});

const signedIn = (roles: string[]) => ({
  authenticated: true,
  mode: "oidc",
  identity: { sub: "u", email: null, name: null, groups: [], roles },
});

describe("CatalogManager: server proxy catalogs (#309)", () => {
  it.each([
    ["operator", "true"],
    ["admin", "true"],
    ["member", "false"],
  ])("shows the list to a %s (can remove: %s)", (role, canAct) => {
    auth.value = signedIn([role]);
    render(<CatalogManagerPage />);
    expect(screen.getByTestId("proxy-catalogs-card")).toHaveAttribute("data-can-act", canAct);
  });

  it("hides it from a signed-out visitor", () => {
    auth.value = { authenticated: false, mode: "oidc", identity: null };
    render(<CatalogManagerPage />);
    expect(screen.queryByTestId("proxy-catalogs-card")).toBeNull();
  });
});
```

  (If `CatalogManager`'s import graph reaches the runtime config, mock it the
  way `proxy-catalog-client.test.ts` mocks the store; the store mock above
  already covers `$builtInCatalog`.)
- [ ] **Implement:** in `CatalogManagerInner`,

```tsx
  const { data: me } = useAuthMe();
  const identity = me?.authenticated ? me.identity : null;
  const canAct =
    identity?.roles.some((r) => r === "operator" || r === "admin") ?? false;
```

  and after the browser catalog grid (before the dialogs):
  `{identity && <div className="mt-8"><ProxyCatalogsCard canAct={canAct} /></div>}`.
  Leave `handleDelete` for browser entries unchanged (Decision 5).

### T7. e2e spec (written here, run by the lead)

File: `app/e2e/proxy.spec.ts`, a new `describe` (the dev-bypass identity is an
operator; the config's `extraHTTPHeaders.Origin` covers Astro's check).
Namespaced so a failed run's leftovers are cleaned by URL prefix; the
existing tests in this file register `http://localhost:8082`, so never assume
an empty list.

```ts
import { test, expect, type APIRequestContext } from "@playwright/test";

test.describe("Server proxy catalogs (#309)", () => {
  const PREFIX = "https://e2e-proxy-309.example.org";
  const URL_309 = `${PREFIX}/stac`;

  async function cleanup(request: APIRequestContext) {
    const { catalogs } = await (await request.get("/api/proxy-catalogs")).json();
    for (const c of catalogs as { id: string; url: string }[]) {
      if (c.url.startsWith(PREFIX)) await request.delete(`/api/proxy-catalogs/${c.id}`);
    }
  }
  test.beforeEach(async ({ request }) => cleanup(request));
  test.afterEach(async ({ request }) => cleanup(request));

  test("an operator removes a registered catalog and the proxy refuses it", async ({
    page,
    request,
  }) => {
    const created = await request.post("/api/proxy-catalogs", {
      data: { url: URL_309, name: "E2E 309" },
    });
    expect(created.status()).toBe(201);
    const { id } = await created.json();

    const target = { "X-Proxy-Target": `${URL_309}/collections` };
    const before = await request.get("/api/proxy", { headers: target });
    // Registered: the gate lets it through (the host does not exist, so the
    // fetch itself fails), i.e. anything but the not-registered refusal.
    expect(await before.text()).not.toContain("proxy_target_not_registered");

    await page.goto("/catalogs");
    const row = page.getByTestId(`proxy-catalog-row-${id}`);
    await expect(row).toContainText("E2E 309");
    await row.getByRole("button", { name: `Remove ${URL_309} from the server proxy` }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toContainText("for everyone");
    await dialog.getByRole("button", { name: "Remove" }).click();
    await expect(row).toHaveCount(0);

    const after = await request.get("/api/proxy", { headers: target });
    expect(after.status()).toBe(403);
    expect((await after.json()).code).toBe("proxy_target_not_registered");
  });
});
```

  Merge the import with the file's existing one. Do not run it.

### T8. Docs

- `docs/backend.md` route table: `/api/proxy-catalogs/[id]` → "Remove a
  registered catalog (operator+, audited as `proxy_catalog` delete with the
  removed `url` and `name` in `detail`; hard delete). The `/catalogs` page
  lists the registered catalogs and offers Remove to operators and admins."
- `docs/FEATURES.md` CORS proxy row: append "operators and admins see and
  remove registered catalogs on `/catalogs` (#309)".
- `docs/ISSUES.md`, the #265 proxy entry: add a **Removal (#309)** bullet:
  hard delete, the audit row names the URL; browsers that still have the
  catalog with the proxy on get the not-registered message; saving a catalog
  with the proxy on registers it again; operators see the audit row only if
  they share a group with whoever removed it (admins see all). Keep the
  existing **Cache** bullet (15 s on other pods) as is.

### T9. Gates (implementer)

```bash
cd /Users/caesterlein/Projects/TechTraverse/stac-higher/.claude/worktrees/issue-309-proxy-catalog-admin
npm install
cd app && npx vitest run --project unit \
  src/__tests__/proxy-catalogs-storage.test.ts \
  src/__tests__/api-proxy-catalogs.test.ts \
  src/__tests__/authz-proxy-catalogs-gate.test.ts \
  src/__tests__/proxy-catalog-removal.test.ts \
  src/__tests__/proxy-catalog-queries.test.tsx \
  src/__tests__/proxy-catalogs-card.test.tsx \
  src/__tests__/catalog-manager-proxy-card.test.tsx \
  src/__tests__/proxy.test.ts src/__tests__/proxy-catalog-client.test.ts
cd .. && npm run verify
```

`npm run verify` (typecheck, build, bundle check, unit tests) must pass.
No pipeline change, so no pytest/ruff.

### T10. Lead-only steps (for the PR body)

1. **e2e** (`proxy.spec.ts` changed): read the `run-e2e` skill; `astro dev
   stop` first, then `cd app && npm run test:e2e:ci`.
2. **Live check** on the compose stack in oidc mode (alice = operator,
   bob = member, carol = admin, `infra/keycloak/realm-stac-higher.json`):
   - alice: on `/catalogs` add a public catalog with "Proxy through server"
     on → "Catalog allowed for the server proxy" toast → it appears under
     **Server proxy catalogs**; Browse works.
   - bob: sees the list, no Remove button.
   - alice: Remove → the dialog says the proxy stops reaching it for
     everyone → confirm → the row disappears. Browse on her browser entry
     shows "This catalog is not allowed for the server proxy…"; Test
     Connection shows the same toast. A request to `/api/proxy` with
     `X-Proxy-Target: <catalog>/collections` answers 403
     `proxy_target_not_registered`.
   - Audit row: `SELECT actor, action, resource_type, resource_id, detail
     FROM stac_higher.audit_log WHERE resource_type = 'proxy_catalog' ORDER
     BY at DESC LIMIT 2;` → a `delete` with `detail.url`, `detail.name`,
     `outcome: allowed`, `status: 200`. carol sees it in the audit view.

## Out of scope

- Editing a registered catalog's name or URL (remove and register again).
- Showing in the browser's catalog cards whether each proxied entry is
  registered.
- Adding `url` to the **register** audit row (see open questions).
- Narrowing which methods or paths the proxy forwards (existing `docs/ISSUES.md`
  item).

## Open questions for the lead

1. **Remove role:** the plan keeps operator|admin (same as register, the
   existing route and tests). Admin-only would need an in-route `isAdmin`
   re-check (the C-3 pattern) and a guard 403 → `route_forbidden` row. Keep
   operator+?
2. **Members see the list read-only.** The GET is already open to them and it
   tells them which catalogs work through the proxy. Hide it from members
   instead?
3. **Register audit row:** add `locals.auditDetail = { url, name }` to `POST
   /api/proxy-catalogs` as well, so both ends of a registration's life name
   the URL? Two lines; left out to keep this issue to removal.
4. **Audit visibility of a global resource:** an operator in another group
   cannot see a colleague's removal (only admins see everything). Accept, or
   file a follow-up?
