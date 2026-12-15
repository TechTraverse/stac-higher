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
