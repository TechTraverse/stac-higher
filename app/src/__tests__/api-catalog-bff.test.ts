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
vi.mock("@/lib/gc/marks", () => ({
  markAssetGcTolerant: vi.fn(async () => {}),
}));
// Z-2 hook: cube sinks on collection delete.
vi.mock("@/lib/cubes/storage", () => ({
  cubeSinksOnCollectionDeleteTolerant: vi.fn(async () => {}),
}));

import type { CanonicalRole } from "@/lib/auth/types";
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

type RouteHandler = (ctx: never) => Promise<Response> | Response;

function call(
  handler: RouteHandler,
  path: string,
  {
    method = "POST",
    body,
    locals = ADMIN_LOCALS,
  }: { method?: string; body?: unknown; locals?: Record<string, unknown> } = {},
) {
  const url = new URL(`http://localhost:4321/api/catalog/${path}`);
  const request = new Request(url, {
    method,
    headers: body !== undefined ? { "Content-Type": "application/json" } : {},
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  return handler({
    url,
    request,
    params: { path },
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
  const owned = () =>
    makeCollectionSettings({ collectionId: "B", groupId: "group-b" });

  it.each([
    "collections/B%3Fx",
    "collections/B%23x",
    "collections/B%2Fx",
    "collections/B?x",
    "collections/B#x",
    "collections/B%5Cx",
    "collections/B\\x",
    "collections/B%25x",
    "collections/..",
    "collections/.",
    "collections/A/items/..",
    "collections/A/items/.",
    "collections/..%2FB",
    "collections/B\u0000x",
  ])("refuses unsafe id segment %s (400, nothing forwarded)", async (path) => {
    const method = "DELETE";
    const res = await call(deleteRoute, path, { method });
    expect(res.status).toBe(400);
    expect(safeFetch).not.toHaveBeenCalled();
  });

  it("the ownership check sees the id that is forwarded (encoded per segment)", async () => {
    vi.mocked(getCollectionSettings).mockResolvedValue(owned());
    const res = await call(deleteRoute, "collections/B", {
      method: "DELETE",
      locals: sessionAs(["operator"], ["group-a"]),
    });
    expect(res.status).toBe(403);
    expect(getCollectionSettings).toHaveBeenCalledWith("B");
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
    for (const [h, m] of [[putRoute, "PUT"]] as const) {
      const res = await call(h, "collections/c1", { method: m, body: { id: "other" } });
      expect(res.status).toBe(400);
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
    expect(await ok(putRoute, "collections/c1", "PUT", { title: "t" })).toBe(201);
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
