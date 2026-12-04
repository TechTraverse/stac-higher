// @vitest-environment node
// (server route — presigning is offline, so no network / no MinIO needed)
import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("@/lib/collections/settings", () => ({
  getCollectionSettings: vi.fn(),
}));

vi.mock("@/lib/uploads/storage", () => ({
  createStagedUpload: vi.fn().mockResolvedValue({
    id: "0d9c2f64-8f3a-4a5e-9b7d-1c2e3f405060",
    expiresAt: "2026-08-31T10:00:00.000Z",
  }),
}));

import { getCollectionSettings } from "@/lib/collections/settings";
import type { CollectionSettings } from "@/lib/collections/settings";
import { POST as uploadsRoute } from "@/pages/api/uploads/index";
import { matchGatedRoute } from "@/lib/authz/permissions";
import type { AuthContext, CanonicalRole } from "@/lib/auth/types";

function authed(roles: CanonicalRole[]): AuthContext {
  return {
    authenticated: true,
    mode: "bypass",
    identity: { sub: "user-1", email: null, name: null, groups: ["g"], roles },
  };
}
const mockSettings = vi.mocked(getCollectionSettings);

function settings(overrides: Partial<CollectionSettings> = {}): CollectionSettings {
  return {
    collectionId: "sentinel-2",
    groupId: "g",
    externallyWritable: false,
    retentionDays: null,
    retentionMaxItems: null,
    gcGraceDays: 30,
    archived: false,
    servingEnabled: false,
    ...overrides,
  };
}

beforeEach(() => {
  mockSettings.mockReset();
  mockSettings.mockResolvedValue(settings());
});

const anonymous: AuthContext = { authenticated: false, mode: "oidc", identity: null };

function call(
  auth: AuthContext,
  body: unknown,
  extra: { bearerToken?: string; auditDetail?: Record<string, unknown> } = {},
) {
  const url = new URL("http://localhost:4321/api/uploads");
  const request = new Request(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return uploadsRoute({ url, locals: Object.assign(extra, { auth }), request, params: {} } as never);
}

const validBody = {
  collection: "sentinel-2",
  item: "S2A_001",
  files: [{ filename: "B04.tif", contentType: "image/tiff" }],
};

describe("POST /api/uploads", () => {
  it("is gated as an operator+ create in the policy table", () => {
    expect(matchGatedRoute("POST", "/api/uploads")).toEqual({
      action: "create",
      resourceType: "upload",
      resourceId: null,
    });
  });

  it("401s an anonymous caller", async () => {
    const res = await call(anonymous, validBody);
    expect(res.status).toBe(401);
  });

  it("403s an authenticated member without the operator role", async () => {
    const res = await call(authed(["member"]), validBody);
    expect(res.status).toBe(403);
  });

  it("400s a malformed body", async () => {
    const res = await call(authed(["operator"]), { collection: "c" });
    expect(res.status).toBe(400);
  });

  it("400s a path-traversal collection", async () => {
    const res = await call(authed(["operator"]), { ...validBody, collection: ".." });
    expect(res.status).toBe(400);
  });

  it("returns a presigned PUT URL and the asset href for an operator", async () => {
    const res = await call(authed(["operator"]), validBody);
    expect(res.status).toBe(200);
    const body = (await res.json()) as {
      uploads: { filename: string; key: string; url: string; href: string }[];
    };
    expect(body.uploads).toHaveLength(1);
    const up = body.uploads[0];
    expect(up.key).toBe("assets/sentinel-2/S2A_001/B04.tif");
    expect(up.href).toBe("/api/assets/sentinel-2/S2A_001/B04.tif");
    expect(up.url).toContain("X-Amz-Signature=");
  });

  describe("canonical mode preconditions (#214)", () => {
    const opIn = () => authed(["operator"]); // groups: ["g"]
    const opOut: AuthContext = {
      authenticated: true,
      mode: "bypass",
      identity: { sub: "u2", email: null, name: null, groups: ["other"], roles: ["operator"] },
    };

    it("403s an operator outside the owning group and mints nothing", async () => {
      const res = await call(opOut, validBody);
      expect(res.status).toBe(403);
      expect(((await res.json()) as { code: string }).code).toBe("forbidden");
    });

    it("409s an archived collection, even for the owning group and admins", async () => {
      mockSettings.mockResolvedValue(settings({ archived: true }));
      for (const auth of [opIn(), authed(["admin"])]) {
        const res = await call(auth, validBody);
        expect(res.status).toBe(409);
        expect(((await res.json()) as { code: string }).code).toBe("collection_archived");
      }
    });

    it("allows the owning-group operator, an admin, and any operator on an unowned collection", async () => {
      expect((await call(opIn(), validBody)).status).toBe(200);
      expect((await call({ ...opOut, identity: { ...opOut.identity!, roles: ["admin"] } }, validBody)).status).toBe(200);
      mockSettings.mockResolvedValue(settings({ groupId: null }));
      expect((await call(opOut, validBody)).status).toBe(200);
    });

    it("does NOT require externally_writable for a browser session", async () => {
      mockSettings.mockResolvedValue(settings({ externallyWritable: false }));
      expect((await call(opIn(), validBody)).status).toBe(200);
    });

    it("refuses bearer-token callers (tokens use staged mode)", async () => {
      const res = await call(opIn(), validBody, { bearerToken: "tok" });
      expect(res.status).toBe(403);
      expect(((await res.json()) as { code: string }).code).toBe("canonical_uploads_session_only");
    });

    it("fails closed (500) when settings cannot be read", async () => {
      mockSettings.mockRejectedValue(new Error("db down"));
      const res = await call(opIn(), validBody);
      expect(res.status).toBe(500);
    });

    it("records collection and item in the audit detail", async () => {
      const extra: { auditDetail?: Record<string, unknown> } = {};
      await call(opIn(), validBody, extra);
      expect(extra.auditDetail).toMatchObject({ collection: "sentinel-2", item: "S2A_001" });
    });

    it("records the collection in the audit detail for staged mode too", async () => {
      const extra: { auditDetail?: Record<string, unknown> } = {};
      await call(opIn(), { collection: "sentinel-2", files: validBody.files }, extra);
      expect(extra.auditDetail).toMatchObject({ collection: "sentinel-2" });
      expect(extra.auditDetail).not.toHaveProperty("item", expect.anything());
    });

    it("400s unsafe collection/item/filename BEFORE any database call", async () => {
      for (const body of [
        { ...validBody, collection: "a\u0000b" },
        { ...validBody, item: "a/b" },
        { ...validBody, files: [{ filename: "..", contentType: "image/tiff" }] },
      ]) {
        const res = await call(opIn(), body);
        expect(res.status).toBe(400);
      }
      expect(mockSettings).not.toHaveBeenCalled();
    });

    it("does not record unvalidated values in the audit detail of a rejected request", async () => {
      const extra: { auditDetail?: Record<string, unknown> } = {};
      await call(opIn(), { ...validBody, collection: "a\u0000b" }, extra);
      expect(extra.auditDetail).toBeUndefined();
    });

    it("answers unexpected errors with a generic 500 (detail only in the log), both modes", async () => {
      const log = vi.spyOn(console, "error").mockImplementation(() => {});
      mockSettings.mockRejectedValue(new Error("password authentication failed for user x"));
      for (const body of [validBody, { collection: "sentinel-2", files: validBody.files }]) {
        const res = await call(opIn(), body);
        expect(res.status).toBe(500);
        expect(JSON.stringify(await res.json())).not.toContain("password");
      }
      expect(log.mock.calls.flat().join(" ")).toContain("password authentication failed");
      log.mockRestore();
    });
  });
});
