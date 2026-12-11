// @vitest-environment node
/** /api/proxy-catalogs routes (#265): auth, role, URL validation, idempotence. Storage is mocked. */
import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("@/lib/proxy/storage", () => ({
  listProxyCatalogs: vi.fn(),
  registerProxyCatalog: vi.fn(),
  deleteProxyCatalog: vi.fn(),
}));
vi.mock("@/lib/db/migrate", () => ({ runMigrations: vi.fn(async () => {}) }));

import type { AuthContext, CanonicalRole } from "@/lib/auth/types";
import {
  deleteProxyCatalog,
  listProxyCatalogs,
  registerProxyCatalog,
  type ProxyCatalog,
} from "@/lib/proxy/storage";
import { GET, POST } from "@/pages/api/proxy-catalogs/index";
import { DELETE } from "@/pages/api/proxy-catalogs/[id]";

const mockList = vi.mocked(listProxyCatalogs);
const mockRegister = vi.mocked(registerProxyCatalog);
const mockDelete = vi.mocked(deleteProxyCatalog);

const ID = "3a9f1c2e-0000-4000-8000-0000000000d1";
const cat: ProxyCatalog = {
  id: ID,
  url: "https://stac.example.org/api",
  name: "Example",
  created_by: "user-1",
  created_at: "2026-12-09T00:00:00.000Z",
};

const authed = (roles: CanonicalRole[]): AuthContext => ({
  authenticated: true,
  mode: "oidc",
  identity: { sub: "user-1", email: null, name: null, groups: [], roles },
});
const anon: AuthContext = { authenticated: false, mode: "oidc", identity: null };

type Handler = (ctx: never) => Promise<Response> | Response;
function call(
  handler: Handler,
  auth: AuthContext,
  { body, id = ID }: { body?: unknown; id?: string } = {},
) {
  const url = new URL("http://localhost:4321/api/proxy-catalogs");
  return handler({
    url,
    locals: { auth },
    request: new Request(url, {
      method: body === undefined ? "GET" : "POST",
      body: body === undefined ? undefined : JSON.stringify(body),
    }),
    params: { id },
  } as never);
}

beforeEach(() => {
  mockList.mockReset().mockResolvedValue([cat]);
  mockRegister.mockReset().mockResolvedValue({ catalog: cat, created: true });
  mockDelete.mockReset().mockResolvedValue({ url: cat.url, name: cat.name });
});

describe("GET /api/proxy-catalogs", () => {
  it("401s anonymous callers with { error, code }", async () => {
    const res = await call(GET, anon);
    expect(res.status).toBe(401);
    expect((await res.json()).code).toBe("unauthenticated");
  });

  it("lists for any signed-in role, member included", async () => {
    const res = await call(GET, authed(["member"]));
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ catalogs: [cat] });
  });
});

describe("POST /api/proxy-catalogs", () => {
  it("401s anonymous callers", async () => {
    expect((await call(POST, anon, { body: { url: cat.url } })).status).toBe(401);
  });

  it("403s a member (role check in-route as well as at the guard)", async () => {
    const res = await call(POST, authed(["member"]), { body: { url: cat.url } });
    expect(res.status).toBe(403);
    expect((await res.json()).code).toBe("forbidden");
    expect(mockRegister).not.toHaveBeenCalled();
  });

  it.each<CanonicalRole>(["operator", "admin"])("registers for %s, 201", async (role) => {
    const res = await call(POST, authed([role]), {
      body: { url: "HTTPS://Stac.Example.org/api/", name: " Example " },
    });
    expect(res.status).toBe(201);
    expect((await res.json()).id).toBe(ID);
    expect(mockRegister).toHaveBeenCalledWith({
      url: "https://stac.example.org/api",
      name: "Example",
      createdBy: "user-1",
    });
  });

  it("answers 200 when the catalog was already registered", async () => {
    mockRegister.mockResolvedValue({ catalog: cat, created: false });
    const res = await call(POST, authed(["operator"]), { body: { url: cat.url } });
    expect(res.status).toBe(200);
    expect((await res.json()).id).toBe(ID);
  });

  it.each([
    ["ftp://a.com", "scheme"],
    ["https://u:p@a.com", "userinfo"],
    ["https://a.com/x?y=1", "query"],
    ["http://127.0.0.1:8081", "private"],
    ["nope", "invalid"],
  ])("400s %s with code invalid_url", async (url) => {
    const res = await call(POST, authed(["operator"]), { body: { url } });
    expect(res.status).toBe(400);
    const body = await res.json();
    expect(body.code).toBe("invalid_url");
    expect(typeof body.error).toBe("string");
    expect(mockRegister).not.toHaveBeenCalled();
  });

  it("400s a missing url or a non-JSON body", async () => {
    expect((await call(POST, authed(["operator"]), { body: {} })).status).toBe(400);
    expect((await call(POST, authed(["operator"]), { body: { url: 5 } })).status).toBe(400);
  });
});

describe("POST /api/proxy-catalogs audit detail (#309)", () => {
  async function register(auth: AuthContext, body: unknown) {
    const locals: { auth: AuthContext; auditDetail?: Record<string, unknown> } = { auth };
    const url = new URL("http://localhost:4321/api/proxy-catalogs");
    const res = await POST({
      url,
      locals,
      request: new Request(url, { method: "POST", body: JSON.stringify(body) }),
    } as never);
    return { res, locals };
  }

  it("hands the normalized URL and name to the audit row", async () => {
    const { res, locals } = await register(authed(["operator"]), {
      url: "HTTPS://Stac.Example.org/api/",
      name: " Example ",
    });
    expect(res.status).toBe(201);
    expect(locals.auditDetail).toEqual({ url: "https://stac.example.org/api", name: "Example" });
  });

  it("also names the URL when it was already registered (200)", async () => {
    mockRegister.mockResolvedValue({ catalog: cat, created: false });
    const { res, locals } = await register(authed(["admin"]), { url: cat.url });
    expect(res.status).toBe(200);
    expect(locals.auditDetail).toEqual({ url: cat.url, name: cat.name });
  });

  it("sets no audit detail for a refused or invalid request", async () => {
    const member = await register(authed(["member"]), { url: cat.url });
    expect(member.res.status).toBe(403);
    expect(member.locals.auditDetail).toBeUndefined();
    const bad = await register(authed(["operator"]), { url: "ftp://a.com" });
    expect(bad.res.status).toBe(400);
    expect(bad.locals.auditDetail).toBeUndefined();
  });
});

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
