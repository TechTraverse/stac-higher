// @vitest-environment node
/** #265: registering and removing proxy catalogs is gated + audited. */
import { describe, it, expect } from "vitest";
import { matchGatedRoute } from "@/lib/authz/permissions";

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
