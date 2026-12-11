// @vitest-environment node
/** #265: registering and removing proxy catalogs is gated + audited. */
import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("@/lib/audit/log", () => ({ writeAudit: vi.fn(async () => true) }));

import { writeAudit } from "@/lib/audit/log";
import { applyApiGuard, type GuardContext } from "@/lib/authz/guard";
import { matchGatedRoute } from "@/lib/authz/permissions";
import type { AuthContext, CanonicalRole } from "@/lib/auth/types";

const ID = "3a9f1c2e-0000-4000-8000-0000000000d1";

describe("matchGatedRoute — /api/proxy-catalogs (#265)", () => {
  it("gates register", () => {
    expect(matchGatedRoute("POST", "/api/proxy-catalogs")).toEqual({
      action: "create",
      resourceType: "proxy_catalog",
      resourceId: null,
    });
    expect(matchGatedRoute("POST", "/api/proxy-catalogs/")).not.toBeNull();
  });

  it("gates delete with the row id", () => {
    expect(matchGatedRoute("DELETE", `/api/proxy-catalogs/${ID}`)).toEqual({
      action: "delete",
      resourceType: "proxy_catalog",
      resourceId: ID,
    });
  });

  it("leaves the list read ungated (auth enforced in-route)", () => {
    expect(matchGatedRoute("GET", "/api/proxy-catalogs")).toBeNull();
  });
});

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
    return new Response(
      JSON.stringify(status === 200 ? { deleted: true } : { error: "Catalog not found" }),
      { status, headers: { "Content-Type": "application/json" } },
    );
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
