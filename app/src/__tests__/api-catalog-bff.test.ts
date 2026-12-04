// @vitest-environment node
// (server-side BFF route — no DOM involved)
import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("@/lib/http/safe-fetch", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/http/safe-fetch")>();
  return { ...actual, safeFetch: vi.fn() };
});
vi.mock("@/lib/auth/config", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/auth/config")>();
  return { ...actual, getAuthConfig: vi.fn() };
});
vi.mock("@/lib/auth/session", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/auth/session")>();
  return { ...actual, readSession: vi.fn() };
});
// M2-F hooks: keep the archived check + GC marking away from a real DB.
vi.mock("@/lib/collections/settings", () => ({
  getCollectionSettings: vi.fn(),
}));
vi.mock("@/lib/audit/log", () => ({ writeAudit: vi.fn(async () => {}) }));
vi.mock("@/lib/gc/marks", () => ({
  markAssetGcTolerant: vi.fn(async () => {}),
}));
// Z-2 hook: cube sinks on collection delete.
vi.mock("@/lib/cubes/storage", () => ({
  cubeSinksOnCollectionDeleteTolerant: vi.fn(async () => {}),
}));

import type { CanonicalRole } from "@/lib/auth/types";
import { writeAudit } from "@/lib/audit/log";
import { applyApiGuard } from "@/lib/authz/guard";
import { safeFetch } from "@/lib/http/safe-fetch";
import { getAuthConfig } from "@/lib/auth/config";
import { readSession } from "@/lib/auth/session";
import { getCollectionSettings } from "@/lib/collections/settings";
import { markAssetGcTolerant } from "@/lib/gc/marks";
import { cubeSinksOnCollectionDeleteTolerant } from "@/lib/cubes/storage";
import { makeCollectionSettings } from "./helpers/settings-fixtures";
import { builtinCatalogUrl } from "@/lib/catalog/transactions";
import {
  POST as postRoute,
  PUT as putRoute,
  DELETE as deleteRoute,
} from "@/pages/api/catalog/[...path]";

function authCfg(mode: "bypass" | "oidc") {
  return {
    mode,
    issuer: "http://localhost:8180/realms/stac-higher",
    internalIssuer: "http://localhost:8180/realms/stac-higher",
    clientId: "stac-higher-app",
    redirectUri: "http://localhost:4321/api/auth/callback",
    sessionSecret: mode === "oidc" ? "test-secret" : null,
    sessionMaxAgeS: 28800,
    bearerAudienceClaim: "aud",
    prod: false,
  };
}

function sessionAs(roles: CanonicalRole[], groups: string[]) {
  return {
    auth: {
      authenticated: true,
      mode: "oidc",
      identity: { sub: "u1", email: null, name: null, groups, roles },
    },
  } as Record<string, unknown>;
}
// Default session caller: an admin, so the older tests stay ownership-neutral.
const ADMIN_LOCALS = sessionAs(["admin"], []);

/** `params.path` as Astro 7 derives it: `decodeURI` applied until stable. */
function astroParam(pathname: string): string {
  let cur = pathname;
  for (let i = 0; i < 10; i++) {
    let next: string;
    try {
      next = decodeURI(cur);
    } catch {
      break;
    }
    if (next === cur) break;
    cur = next;
  }
  return cur;
}

type RouteHandler = (ctx: never) => Promise<Response> | Response;

function call(
  handler: RouteHandler,
  path: string,
  {
    method = "POST",
    body,
    locals = ADMIN_LOCALS,
    rawBody,
  }: {
    method?: string;
    body?: unknown;
    locals?: Record<string, unknown>;
    /** Exact bytes to send (body is then only a "has a body" marker). */
    rawBody?: BodyInit;
  } = {},
) {
  const url = new URL(`http://localhost:4321/api/catalog/${path}`);
  const request = new Request(url, {
    method,
    headers: body !== undefined ? { "Content-Type": "application/json" } : {},
    body:
      body === undefined
        ? undefined
        : rawBody !== undefined
          ? rawBody
          : JSON.stringify(body),
  });
  return handler({
    url,
    request,
    params: { path: astroParam(url.pathname.slice("/api/catalog/".length)) },
    cookies: { get: () => undefined, set: () => {}, delete: () => {} },
    locals,
  } as never);
}

function upstream(status = 201, jsonBody: unknown = { id: "c1" }) {
  return new Response(JSON.stringify(jsonBody), {
    status,
    headers: { "content-type": "application/json" },
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(getAuthConfig).mockReturnValue(authCfg("bypass") as never);
  vi.mocked(safeFetch).mockResolvedValue(upstream() as never);
  vi.mocked(getCollectionSettings).mockResolvedValue(
    makeCollectionSettings({ collectionId: "c1" }),
  );
  vi.mocked(cubeSinksOnCollectionDeleteTolerant).mockResolvedValue(undefined);
});

describe("path scoping", () => {
  it.each([
    ["POST", postRoute, "search"],
    ["POST", postRoute, "collections/c1"], // POST on a single collection
    ["PUT", putRoute, "collections"], // PUT on the list
    ["PUT", putRoute, "collections/c1/items"], // PUT on the items list
    ["POST", postRoute, "conformance"],
  ] as const)("404s non-transaction shapes (%s /%s)", async (method, handler, path) => {
    const res = await call(handler, path, { method, body: {} });
    expect(res.status).toBe(404);
    expect(safeFetch).not.toHaveBeenCalled();
  });

  it.each([
    ["POST", postRoute, "collections"],
    ["POST", postRoute, "collections/c1/items"],
    ["PUT", putRoute, "collections/c1"],
    ["PUT", putRoute, "collections/c1/items/i1"],
    ["DELETE", deleteRoute, "collections/c1"],
  ] as const)("forwards transaction shapes (%s /%s)", async (method, handler, path) => {
    const res = await call(handler, path, {
      method,
      body: method === "DELETE" ? undefined : { id: path.split("/").pop() },
    });
    expect(res.status).toBe(201);
    expect(safeFetch).toHaveBeenCalledWith(
      `${builtinCatalogUrl()}/${path}`,
      expect.objectContaining({ method }),
    );
  });
});

describe("token injection (ADR 0008)", () => {
  it("bypass mode forwards with no Authorization header", async () => {
    await call(postRoute, "collections", { body: { id: "c1" } });
    const opts = vi.mocked(safeFetch).mock.calls[0][1] as {
      headers: Record<string, string>;
    };
    expect(opts.headers.authorization).toBeUndefined();
    expect(readSession).not.toHaveBeenCalled();
  });

  it("oidc mode injects the session access token", async () => {
    vi.mocked(getAuthConfig).mockReturnValue(authCfg("oidc") as never);
    vi.mocked(readSession).mockResolvedValue({
      accessToken: "the-access-token",
      refreshToken: null,
      idToken: null,
      expiresAt: 9999999999,
    });
    await call(putRoute, "collections/c1", { method: "PUT", body: { id: "c1" } });
    const opts = vi.mocked(safeFetch).mock.calls[0][1] as {
      headers: Record<string, string>;
    };
    expect(opts.headers.authorization).toBe("Bearer the-access-token");
  });

  it("oidc mode without a session is a 401, nothing forwarded", async () => {
    vi.mocked(getAuthConfig).mockReturnValue(authCfg("oidc") as never);
    vi.mocked(readSession).mockResolvedValue(null);
    const res = await call(postRoute, "collections", { body: { id: "c1" } });
    expect(res.status).toBe(401);
    expect(safeFetch).not.toHaveBeenCalled();
  });
});

describe("forwarding behavior", () => {
  it("passes the JSON body through and returns the upstream status/body", async () => {
    vi.mocked(safeFetch).mockResolvedValue(
      upstream(200, { id: "c9", description: "updated" }) as never,
    );
    const res = await call(putRoute, "collections/c9", {
      method: "PUT",
      body: { id: "c9", description: "updated" },
    });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ id: "c9", description: "updated" });
    const opts = vi.mocked(safeFetch).mock.calls[0][1] as {
      body: ArrayBuffer;
      headers: Record<string, string>;
    };
    expect(opts.headers["content-type"]).toContain("application/json");
    expect(new TextDecoder().decode(opts.body)).toContain('"updated"');
  });

  it("maps upstream failures to a 502", async () => {
    vi.mocked(safeFetch).mockRejectedValue(new Error("connect ECONNREFUSED"));
    const res = await call(postRoute, "collections", { body: { id: "c1" } });
    expect(res.status).toBe(502);
  });
});

describe("retention & GC hooks (M2-F, ADR 0011)", () => {
  it("marks the item prefix after a successful item delete", async () => {
    const res = await call(deleteRoute, "collections/c1/items/i1", {
      method: "DELETE",
    });
    expect(res.ok).toBe(true); // upstream() helper answers 201
    expect(markAssetGcTolerant).toHaveBeenCalledWith({
      collectionId: "c1",
      itemId: "i1",
      reason: "item_delete",
    });
  });

  it("marks the whole-collection prefix after a collection delete", async () => {
    await call(deleteRoute, "collections/c1", { method: "DELETE" });
    expect(markAssetGcTolerant).toHaveBeenCalledWith({
      collectionId: "c1",
      itemId: null,
      reason: "collection_delete",
    });
  });

  it("does not mark when the upstream delete failed", async () => {
    vi.mocked(safeFetch).mockResolvedValue(
      new Response("{}", { status: 404 }) as never,
    );
    await call(deleteRoute, "collections/c1/items/i1", { method: "DELETE" });
    expect(markAssetGcTolerant).not.toHaveBeenCalled();
  });

  it("refuses item writes into an archived collection (409, not forwarded)", async () => {
    vi.mocked(getCollectionSettings).mockResolvedValue(
      makeCollectionSettings({ collectionId: "c1", archived: true }),
    );
    const res = await call(postRoute, "collections/c1/items", {
      body: { id: "i1" },
    });
    expect(res.status).toBe(409);
    expect(safeFetch).not.toHaveBeenCalled();
  });

  it("archived collections still allow item deletes and metadata edits", async () => {
    vi.mocked(getCollectionSettings).mockResolvedValue(
      makeCollectionSettings({ collectionId: "c1", archived: true }),
    );
    expect(
      (await call(deleteRoute, "collections/c1/items/i1", { method: "DELETE" }))
        .ok,
    ).toBe(true);
    // A Response body is single-use — remint the upstream for the second call.
    vi.mocked(safeFetch).mockResolvedValue(upstream() as never);
    expect(
      (
        await call(putRoute, "collections/c1", {
          method: "PUT",
          body: { id: "c1" },
        })
      ).ok,
    ).toBe(true);
  });
});

describe("reserved item id _cube (Z-2, virtual cube spec §7)", () => {
  const item = (id: string, collection = "cube") => ({
    type: "Feature", id, collection, geometry: null, properties: {}, links: [], assets: {},
  });
  const handlers = { POST: postRoute, PUT: putRoute, DELETE: deleteRoute } as const;
  const send = (method: keyof typeof handlers, path: string, body?: unknown) =>
    call(handlers[method], path, { method, body });

  it("refuses POSTing item _cube into any collection (422, not forwarded)", async () => {
    for (const collection of ["cube", "plain"]) {
      const res = await send("POST", `collections/${collection}/items`, item("_cube", collection));
      expect(res.status).toBe(422);
      expect((await res.json()).code).toBe("reserved_item_id");
    }
    expect(safeFetch).not.toHaveBeenCalled();
  });

  it("refuses _cube inside a FeatureCollection body", async () => {
    const res = await send("POST", "collections/cube/items", {
      type: "FeatureCollection",
      features: [item("a"), item("_cube")],
    });
    expect(res.status).toBe(422);
  });

  it("checks the body id as well as the path id, raw or percent-encoded", async () => {
    expect((await send("PUT", "collections/cube/items/_cube", item("_cube"))).status).toBe(422);
    // A still-encoded id never reaches the reserved-id check: '%' is refused
    // outright (400) because the checked and forwarded id could differ.
    expect((await send("PUT", "collections/cube/items/%5Fcube", item("other"))).status).toBe(400);
    // Body id differing from the path id is now refused before the reserved check.
    expect((await send("PUT", "collections/cube/items/other", item("_cube"))).status).toBe(400);
    expect(safeFetch).not.toHaveBeenCalled();
  });

  it("forwards ordinary ids", async () => {
    expect((await send("POST", "collections/cube/items", item("a"))).status).toBe(201);
    expect(safeFetch).toHaveBeenCalled();
  });

  it("still allows deleting an item named _cube (the GC helper skips its prefix)", async () => {
    vi.mocked(safeFetch).mockResolvedValue(upstream(200) as never);
    expect((await send("DELETE", "collections/cube/items/_cube")).status).toBe(200);
  });
});

describe("collection delete and cube sinks (Z-2)", () => {
  it("hands the deleted collection to the sink hook after a successful delete", async () => {
    vi.mocked(safeFetch).mockResolvedValue(upstream(200) as never);
    await call(deleteRoute, "collections/goes19-cmipc", { method: "DELETE" });
    expect(cubeSinksOnCollectionDeleteTolerant).toHaveBeenCalledWith("goes19-cmipc");
  });

  it("does not touch sinks when the upstream delete failed", async () => {
    vi.mocked(safeFetch).mockResolvedValue(upstream(500) as never);
    await call(deleteRoute, "collections/goes19-cmipc", { method: "DELETE" });
    expect(cubeSinksOnCollectionDeleteTolerant).not.toHaveBeenCalled();
  });

  it("does not touch sinks on an item delete", async () => {
    vi.mocked(safeFetch).mockResolvedValue(upstream(200) as never);
    await call(deleteRoute, "collections/goes19-cmipc/items/i1", { method: "DELETE" });
    expect(cubeSinksOnCollectionDeleteTolerant).not.toHaveBeenCalled();
  });
});

describe("session ownership rule (#213)", () => {
  const owned = () =>
    makeCollectionSettings({ collectionId: "c1", groupId: "group-b" });
  const outsider = () => sessionAs(["operator"], ["group-a"]);
  const writes = [
    ["collection update", putRoute, "collections/c1", "PUT"],
    ["collection delete", deleteRoute, "collections/c1", "DELETE"],
    ["item create", postRoute, "collections/c1/items", "POST"],
    ["item update", putRoute, "collections/c1/items/i1", "PUT"],
    ["item delete", deleteRoute, "collections/c1/items/i1", "DELETE"],
  ] as const;
  const opts = (method: string, locals: Record<string, unknown>, path: string) => ({
    method,
    body: method === "DELETE" ? undefined : { id: path.split("/").pop() },
    locals,
  });

  it.each(writes)(
    "refuses an operator outside the owning group: %s (403, nothing forwarded, no GC mark)",
    async (_n, handler, path, method) => {
      vi.mocked(getCollectionSettings).mockResolvedValue(owned());
      const res = await call(handler, path, opts(method, outsider(), path));
      expect(res.status).toBe(403);
      expect(safeFetch).not.toHaveBeenCalled();
      expect(markAssetGcTolerant).not.toHaveBeenCalled();
      expect(cubeSinksOnCollectionDeleteTolerant).not.toHaveBeenCalled();
    },
  );

  it.each(writes)(
    "allows an owning-group operator: %s",
    async (_n, handler, path, method) => {
      vi.mocked(getCollectionSettings).mockResolvedValue(owned());
      const res = await call(
        handler,
        path,
        opts(method, sessionAs(["operator"], ["group-b"]), path),
      );
      expect(res.status).toBe(201);
    },
  );

  it.each(writes)("allows an admin: %s", async (_n, handler, path, method) => {
    vi.mocked(getCollectionSettings).mockResolvedValue(owned());
    const res = await call(
      handler,
      path,
      opts(method, sessionAs(["admin"], []), path),
    );
    expect(res.status).toBe(201);
  });

  it.each(writes)(
    "allows any operator on an unowned collection (ADR 0003): %s",
    async (_n, handler, path, method) => {
      // default beforeEach settings: groupId null
      const res = await call(handler, path, opts(method, outsider(), path));
      expect(res.status).toBe(201);
    },
  );

  it("creating a collection is not an ownership question (no settings read)", async () => {
    const res = await call(postRoute, "collections", {
      body: { id: "new" },
      locals: outsider(),
    });
    expect(res.status).toBe(201);
    expect(getCollectionSettings).not.toHaveBeenCalled();
  });

  it("does not apply the bearer-only rules to sessions (externally_writable stays false)", async () => {
    vi.mocked(getCollectionSettings).mockResolvedValue(
      makeCollectionSettings({
        collectionId: "c1",
        groupId: "group-b",
        externallyWritable: false,
      }),
    );
    const res = await call(
      postRoute,
      "collections/c1/items",
      opts("POST", sessionAs(["operator"], ["group-b"]), "collections/c1/items"),
    );
    expect(res.status).toBe(201);
  });

  it("fails closed when settings are unreadable (503, nothing forwarded)", async () => {
    vi.mocked(getCollectionSettings).mockRejectedValue(new Error("db down"));
    const res = await call(deleteRoute, "collections/c1", {
      method: "DELETE",
      locals: outsider(),
    });
    expect(res.status).toBe(503);
    expect(safeFetch).not.toHaveBeenCalled();
  });

  it("refuses an unauthenticated session caller (defense in depth)", async () => {
    const res = await call(deleteRoute, "collections/c1", {
      method: "DELETE",
      locals: {},
    });
    expect(res.status).toBe(401);
    expect(safeFetch).not.toHaveBeenCalled();
  });
});

describe("id integrity: checked id === forwarded id (#213 follow-up)", () => {
  const forwardedUrl = () => vi.mocked(safeFetch).mock.calls[0][0] as string;

  it.each([
    "collections/B%3Fx",
    "collections/B%23x",
    "collections/B%2Fx",
    "collections/B%5Cx",
    "collections/..%2FB",
    "collections/B%00x",
    "collections/B%1Fx",
    "collections/B%ZZ", // malformed escape
  ])("refuses unsafe id segment %s (400, nothing forwarded)", async (path) => {
    const res = await call(deleteRoute, path, { method: "DELETE" });
    expect(res.status).toBe(400);
    expect((await res.json()).code).toBe("invalid_id");
    expect(safeFetch).not.toHaveBeenCalled();
  });

  it("accepts reserved characters: 'a:b' arrives as a%3Ab, is checked as a:b, forwarded encoded", async () => {
    vi.mocked(getCollectionSettings).mockResolvedValue(
      makeCollectionSettings({ collectionId: "a:b", groupId: "group-b" }),
    );
    const res = await call(deleteRoute, `collections/${encodeURIComponent("a:b")}`, {
      method: "DELETE",
      locals: sessionAs(["operator"], ["group-b"]),
    });
    expect(res.status).toBe(201);
    expect(getCollectionSettings).toHaveBeenCalledWith("a:b");
    expect(forwardedUrl()).toBe(`${builtinCatalogUrl()}/collections/a%3Ab`);
    expect(markAssetGcTolerant).toHaveBeenCalledWith(
      expect.objectContaining({ collectionId: "a:b" }),
    );
  });

  it("does not decode twice: %253F is the literal id '%3F'", async () => {
    await call(deleteRoute, "collections/%253F", { method: "DELETE" });
    expect(getCollectionSettings).toHaveBeenCalledWith("%3F");
    expect(forwardedUrl()).toBe(`${builtinCatalogUrl()}/collections/%253F`);
  });

  it("ownership is evaluated on the decoded id", async () => {
    vi.mocked(getCollectionSettings).mockImplementation(async (id: string) =>
      makeCollectionSettings({ collectionId: id, groupId: id === "a:b" ? "group-b" : null }),
    );
    const res = await call(deleteRoute, "collections/a%3Ab", {
      method: "DELETE",
      locals: sessionAs(["operator"], ["group-a"]),
    });
    expect(res.status).toBe(403);
    expect(safeFetch).not.toHaveBeenCalled();
  });

  it("builds the upstream URL from validated ids with encodeURIComponent", async () => {
    await call(putRoute, "collections/my col/items/é 1", {
      method: "PUT",
      body: { id: "é 1" },
    });
    expect(forwardedUrl()).toBe(
      `${builtinCatalogUrl()}/collections/my%20col/items/%C3%A9%201`,
    );
  });
});

describe("body target must match the path (#213 follow-up)", () => {
  const feature = (extra: Record<string, unknown> = {}) => ({
    type: "Feature", geometry: null, properties: {}, ...extra,
  });

  it("refuses a collection PUT/PATCH whose body id differs", async () => {
    for (const method of ["PUT", "PATCH"]) {
      const res = await call(putRoute, "collections/c1", { method, body: { id: "other" } });
      expect(res.status).toBe(400);
      expect((await res.json()).code).toBe("target_mismatch");
    }
    expect(safeFetch).not.toHaveBeenCalled();
  });

  it("collection PUT must carry the URL id; PATCH may omit it", async () => {
    expect((await call(putRoute, "collections/c1", { method: "PUT", body: { title: "t" } })).status).toBe(400);
    vi.mocked(safeFetch).mockResolvedValue(upstream() as never);
    expect((await call(putRoute, "collections/c1", { method: "PATCH", body: { title: "t" } })).status).toBe(201);
  });

  it("refuses a collection JSON Patch on /id", async () => {
    const res = await call(putRoute, "collections/c1", {
      method: "PATCH",
      body: [{ op: "replace", path: "/id", value: "other" }],
    });
    expect(res.status).toBe(400);
    expect(safeFetch).not.toHaveBeenCalled();
  });

  it.each([
    ["not JSON", "{nope"],
    ["NaN literal", '{"id":"c1","x":NaN}'],
    ["Infinity literal", '{"id":"c1","x":Infinity}'],
    ["BOM-led", "\uFEFF{\"id\":\"c1\"}"],
    ["invalid UTF-8", new Uint8Array([0x7b, 0xff, 0x7d])],
    ["UTF-16LE", new Uint8Array([...'{"id":"other"}'].flatMap((c) => [c.charCodeAt(0), 0]))],
  ] as const)("refuses an unparseable write body (%s) instead of forwarding it", async (_n, raw) => {
    for (const [h, method, path] of [
      [putRoute, "PUT", "collections/c1"],
      [putRoute, "PATCH", "collections/c1"],
      [postRoute, "POST", "collections/c1/items"],
      [putRoute, "PUT", "collections/c1/items/i1"],
    ] as const) {
      const res = await call(h, path, { method, body: {}, rawBody: raw as BodyInit });
      expect(res.status).toBe(400);
      expect((await res.json()).code).toBe("invalid_body");
    }
    expect(safeFetch).not.toHaveBeenCalled();
  });

  it("refuses item POST with a different collection, PUT with a different id/collection", async () => {
    expect(
      (await call(postRoute, "collections/c1/items", { body: feature({ id: "i", collection: "other" }) })).status,
    ).toBe(400);
    expect(
      (await call(postRoute, "collections/c1/items", {
        body: { type: "FeatureCollection", features: [feature({ id: "a", collection: "c1" }), feature({ id: "b", collection: "other" })] },
      })).status,
    ).toBe(400);
    expect(
      (await call(putRoute, "collections/c1/items/i1", { method: "PUT", body: feature({ id: "other", collection: "c1" }) })).status,
    ).toBe(400);
    expect(
      (await call(putRoute, "collections/c1/items/i1", { method: "PUT", body: feature({ id: "i1", collection: "other" }) })).status,
    ).toBe(400);
    expect(safeFetch).not.toHaveBeenCalled();
  });

  it("refuses JSON Patch operations on /id, /collection or the whole document", async () => {
    const patchRoute = putRoute; // same handler; method drives behaviour
    for (const path of ["/id", "/collection", ""]) {
      const res = await call(patchRoute, "collections/c1/items/i1", {
        method: "PATCH",
        body: [{ op: "replace", path, value: "x" }],
      });
      expect(res.status).toBe(400);
    }
    expect(safeFetch).not.toHaveBeenCalled();
  });

  it("passes matching ids, absent ids, merge-patch bodies and other JSON Patch ops", async () => {
    const ok = async (h: RouteHandler, path: string, method: string, body: unknown) => {
      vi.mocked(safeFetch).mockResolvedValue(upstream() as never);
      return (await call(h, path, { method, body })).status;
    };
    expect(await ok(putRoute, "collections/c1", "PUT", { id: "c1" })).toBe(201);
    expect(await ok(putRoute, "collections/c1", "PATCH", { title: "t" })).toBe(201);
    expect(await ok(putRoute, "collections/c1/items/i1", "PUT", feature({ id: "i1", collection: "c1" }))).toBe(201);
    expect(await ok(putRoute, "collections/c1/items/i1", "PATCH", { properties: { a: 1 } })).toBe(201);
    expect(await ok(putRoute, "collections/c1/items/i1", "PATCH", [{ op: "add", path: "/properties/a", value: 1 }])).toBe(201);
    expect(await ok(postRoute, "collections/c1/items", "POST", feature({ id: "new", collection: "c1" }))).toBe(201);
  });

  it("still forwards the original body bytes", async () => {
    await call(putRoute, "collections/c1", { method: "PUT", body: { id: "c1", title: "t" } });
    const opts = vi.mocked(safeFetch).mock.calls[0][1] as { body: ArrayBuffer };
    expect(new TextDecoder().decode(opts.body)).toBe('{"id":"c1","title":"t"}');
  });
});

describe("guard and route agree on the same request (forwarded ≡ gated + audited)", () => {
  // Each: [method, encoded path, id the route must check/forward, audit id].
  const cases = [
    ["DELETE", "collections/a%255Cb", "a%5Cb", "a%5Cb", "collections/a%255Cb"],
    ["DELETE", "collections/%252E%252E", "%2E%2E", "%2E%2E", "collections/%252E%252E"],
    ["DELETE", "collections/x/items/y%255Cz", "x", "x/y%5Cz", "collections/x/items/y%255Cz"],
    ["POST", "collections/a%255Cb/items", "a%5Cb", null, "collections/a%255Cb/items"],
    ["DELETE", "collections/%2574heirs", "%74heirs", "%74heirs", "collections/%2574heirs"],
    ["DELETE", "collections/x/items/%252E%252E", "x", "x/%2E%2E", "collections/x/items/%252E%252E"],
  ] as const;

  it.each(cases)("%s /%s", async (method, path, checkedCollection, auditId, forwarded) => {
    const handler = method === "POST" ? postRoute : deleteRoute;
    const url = new URL(`http://localhost:4321/api/catalog/${path}`);
    // Astro may hand the guard an already-decoded `context.url`: simulate it.
    const decodedUrl = { pathname: astroParam(url.pathname) } as unknown as URL;
    const request = new Request(url, {
      method,
      headers: method === "POST" ? { "Content-Type": "application/json" } : {},
      body: method === "POST" ? JSON.stringify({ type: "Feature", geometry: null, properties: {} }) : undefined,
    });
    const res = await applyApiGuard(
      { request, url: decodedUrl, locals: ADMIN_LOCALS as never },
      async () =>
        handler({
          url,
          request,
          params: { path: astroParam(url.pathname.slice("/api/catalog/".length)) },
          cookies: { get: () => undefined, set: () => {}, delete: () => {} },
          locals: ADMIN_LOCALS,
        } as never),
    );
    expect(res.status).toBe(201); // gated (admin passes) AND forwarded
    expect(vi.mocked(safeFetch).mock.calls[0][0]).toBe(`${builtinCatalogUrl()}/${forwarded}`);
    expect(getCollectionSettings).toHaveBeenCalledWith(checkedCollection);
    const audit = vi.mocked(writeAudit).mock.calls.at(-1)?.[0];
    expect(audit).toBeDefined();
    if (auditId !== null) expect(audit?.resourceId).toBe(auditId);
    expect((audit?.detail as { path: string }).path).toBe(`/api/catalog/${path}`);
  });
});

describe("no fallback to the decoded path", () => {
  // The guard only classifies the raw pathname when it is literally under
  // /api/catalog/; the route must refuse anything else rather than classify
  // Astro's decoded `params.path` (a second view the guard never saw).
  it.each(["/api/%63atalog/collections/c1", "/API/catalog/collections/c1"])(
    "refuses DELETE %s without forwarding",
    async (pathname) => {
      const url = new URL(`http://localhost:4321${pathname}`);
      const request = new Request(url, { method: "DELETE" });
      const res = await deleteRoute({
        url,
        request,
        params: { path: "collections/c1" },
        cookies: { get: () => undefined, set: () => {}, delete: () => {} },
        locals: ADMIN_LOCALS,
      } as never);
      expect(res.status).toBe(404);
      expect(safeFetch).not.toHaveBeenCalled();
    },
  );
});
