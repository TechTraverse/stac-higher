// @vitest-environment node
// (server-side routes — no DOM involved)
/**
 * #252: the list of a collection's given-up catalog changes and the two
 * verbs on them (replay, dismiss). Storage is mocked; the SQL is pinned in
 * dispatch-dead-letters-storage.test.ts.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("@/lib/collections/settings", () => ({
  getCollectionSettings: vi.fn(),
}));
vi.mock("@/lib/dispatch/dead-letters", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/dispatch/dead-letters")>();
  return { ...actual, listDeadLetters: vi.fn(), moveDeadLetters: vi.fn() };
});

import { getCollectionSettings } from "@/lib/collections/settings";
import { listDeadLetters, moveDeadLetters } from "@/lib/dispatch/dead-letters";
import { makeCollectionSettings } from "./helpers/settings-fixtures";
import { GET as listRoute } from "@/pages/api/collections/[id]/dispatch-dead-letters";
import { POST as replayRoute } from "@/pages/api/collections/[id]/dispatch-dead-letters/replay";
import { POST as dismissRoute } from "@/pages/api/collections/[id]/dispatch-dead-letters/dismiss";
import type { AuthContext, CanonicalRole } from "@/lib/auth/types";

const COLLECTION = "sentinel-2";
const ROW_A = "3a9f1c2e-0000-4000-8000-0000000000d1";
const EO = "earth-observation";

function authed(roles: CanonicalRole[], groups = [EO]): AuthContext {
  return {
    authenticated: true,
    mode: "bypass",
    identity: { sub: "user-1", email: null, name: null, groups, roles },
  };
}
const anonymous = { authenticated: false } as AuthContext;
const operator = authed(["operator"]);

type RouteHandler = (ctx: never) => Promise<Response> | Response;

function call(
  handler: RouteHandler,
  auth: AuthContext,
  opts: { query?: string; body?: unknown; rawBody?: string } = {},
) {
  const url = new URL(
    `http://localhost:4321/api/collections/${COLLECTION}/dispatch-dead-letters${opts.query ?? ""}`,
  );
  const hasBody = opts.body !== undefined || opts.rawBody !== undefined;
  const request = new Request(url, {
    method: hasBody ? "POST" : "GET",
    ...(hasBody
      ? {
          headers: { "Content-Type": "application/json" },
          body: opts.rawBody ?? JSON.stringify(opts.body),
        }
      : {}),
  });
  return handler({
    url,
    locals: { auth },
    request,
    params: { id: COLLECTION },
  } as never);
}

beforeEach(() => {
  vi.mocked(getCollectionSettings)
    .mockReset()
    .mockResolvedValue(makeCollectionSettings({ collectionId: COLLECTION, groupId: EO }));
  vi.mocked(listDeadLetters).mockReset().mockResolvedValue({ dead_letters: [], total: 0 });
  vi.mocked(moveDeadLetters).mockReset().mockResolvedValue(3);
});

describe("GET .../dispatch-dead-letters", () => {
  it("lists open rows by default, for a member of the collection's group", async () => {
    const res = await call(listRoute, authed(["member"]));
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ dead_letters: [], total: 0 });
    expect(listDeadLetters).toHaveBeenCalledWith(COLLECTION, "open", { limit: 50 });
  });

  it("lists resolved rows and clamps the limit", async () => {
    const res = await call(listRoute, operator, { query: "?state=resolved&limit=500" });
    expect(res.status).toBe(200);
    expect(listDeadLetters).toHaveBeenCalledWith(COLLECTION, "resolved", { limit: 200 });
  });

  it.each([
    ["?state=firing", "state must be one of"],
    ["?limit=0", "limit must be a positive integer"],
    ["?limit=abc", "limit must be a positive integer"],
  ])("refuses %s with a 400", async (query, message) => {
    const res = await call(listRoute, operator, { query });
    expect(res.status).toBe(400);
    expect((await res.json()).error).toContain(message);
    expect(listDeadLetters).not.toHaveBeenCalled();
  });

  it("401s an anonymous caller", async () => {
    const res = await call(listRoute, anonymous);
    expect(res.status).toBe(401);
    expect(await res.json()).toMatchObject({ code: "unauthenticated" });
  });

  it("404s a collection outside the caller's groups", async () => {
    const res = await call(listRoute, authed(["operator"], ["unrelated"]));
    expect(res.status).toBe(404);
    expect(listDeadLetters).not.toHaveBeenCalled();
  });

  it("lets an admin read any collection's rows", async () => {
    const res = await call(listRoute, authed(["admin"], []));
    expect(res.status).toBe(200);
  });

  it("never returns raw database text", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    vi.mocked(listDeadLetters).mockRejectedValue(new Error("relation x does not exist"));
    const res = await call(listRoute, operator);
    expect(res.status).toBe(500);
    expect(await res.json()).toEqual({ error: "internal error" });
  });
});

describe.each([
  ["replay", replayRoute, "requested"],
  ["dismiss", dismissRoute, "dismissed"],
] as const)("POST .../dispatch-dead-letters/%s", (move, route, countKey) => {
  it("applies to the selected rows and reports the count", async () => {
    const res = await call(route, operator, { body: { ids: [ROW_A] } });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ [countKey]: 3 });
    expect(moveDeadLetters).toHaveBeenCalledWith(COLLECTION, move, { ids: [ROW_A] }, "user-1");
  });

  it("applies to every open row with { all: true }", async () => {
    const res = await call(route, operator, { body: { all: true } });
    expect(res.status).toBe(200);
    expect(moveDeadLetters).toHaveBeenCalledWith(COLLECTION, move, { all: true }, "user-1");
  });

  it.each([
    ["an empty body", {}],
    ["both selections", { all: true, ids: [ROW_A] }],
    ["an empty id list", { ids: [] }],
    ["a non-uuid id", { ids: ["abc"] }],
    ["all: false", { all: false }],
  ])("refuses %s with a 400", async (_label, body) => {
    const res = await call(route, operator, { body });
    expect(res.status).toBe(400);
    expect(moveDeadLetters).not.toHaveBeenCalled();
  });

  it("refuses a body that is not JSON", async () => {
    const res = await call(route, operator, { rawBody: "{not json" });
    expect(res.status).toBe(400);
  });

  it("401s an anonymous caller and 403s a member", async () => {
    const anon = await call(route, anonymous, { body: { all: true } });
    expect(anon.status).toBe(401);
    const member = await call(route, authed(["member"]), { body: { all: true } });
    expect(member.status).toBe(403);
    expect(await member.json()).toMatchObject({ code: "forbidden" });
    expect(moveDeadLetters).not.toHaveBeenCalled();
  });

  it("404s a collection outside the caller's groups", async () => {
    const res = await call(route, authed(["operator"], ["unrelated"]), {
      body: { all: true },
    });
    expect(res.status).toBe(404);
    expect(moveDeadLetters).not.toHaveBeenCalled();
  });

  it("never returns raw database text", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    vi.mocked(moveDeadLetters).mockRejectedValue(new Error("relation x does not exist"));
    const res = await call(route, operator, { body: { all: true } });
    expect(res.status).toBe(500);
    expect(await res.json()).toEqual({ error: "internal error" });
  });
});
