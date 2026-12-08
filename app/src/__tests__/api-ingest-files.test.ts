// @vitest-environment node
// (server-side routes — no DOM involved)
/**
 * #75: the ingest-files list and the two verbs (retry, dismiss) on an
 * ingest association's failed files. Storage is mocked; the SQL is pinned in
 * ingest-files-storage.test.ts.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("@/lib/associations/storage", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/lib/associations/storage")>();
  return { ...actual, getAssociation: vi.fn() };
});
vi.mock("@/lib/collections/settings", () => ({
  getCollectionSettings: vi.fn(),
  defaultCollectionSettings: (collectionId: string) => ({
    collectionId,
    groupId: null,
    externallyWritable: false,
    retentionDays: null,
    gcGraceDays: 30,
    archived: false,
    servingEnabled: false,
  }),
}));
vi.mock("@/lib/associations/ingest-files", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/lib/associations/ingest-files")>();
  return { ...actual, listIngestFiles: vi.fn(), moveFailedFiles: vi.fn() };
});

import { getAssociation, type AssociationWithGroup } from "@/lib/associations/storage";
import { getCollectionSettings } from "@/lib/collections/settings";
import {
  encodeCursor,
  listIngestFiles,
  moveFailedFiles,
} from "@/lib/associations/ingest-files";
import { makeCollectionSettings } from "./helpers/settings-fixtures";
import { GET as listRoute } from "@/pages/api/collections/[id]/connections/[assocId]/ingest-files";
import { POST as retryRoute } from "@/pages/api/collections/[id]/connections/[assocId]/ingest-files/retry";
import { POST as dismissRoute } from "@/pages/api/collections/[id]/connections/[assocId]/ingest-files/dismiss";
import type { AuthContext, CanonicalRole } from "@/lib/auth/types";

const COLLECTION = "sentinel-2";
const ASSOC_ID = "3a9f1c2e-0000-4000-8000-0000000000a1";
const FILE_A = "3a9f1c2e-0000-4000-8000-0000000000f1";
const EO = "earth-observation";

const ingestAssoc: AssociationWithGroup = {
  id: ASSOC_ID,
  collection_id: COLLECTION,
  connection_id: "3a9f1c2e-0000-4000-8000-000000000001",
  direction: "ingest",
  enabled: true,
  config: { source_path: "/out", poll_frequency_seconds: 300, storage_mode: "copy" },
  expectation: null,
  flow_stats: {},
  created_by: "user-1",
  created_at: "2026-06-01T00:00:00.000Z",
  updated_at: "2026-06-02T00:00:00.000Z",
  connection: { name: "S3 source", protocol: "s3", status: "ok" },
  connectionGroupId: EO,
};

function authed(roles: CanonicalRole[], groups = [EO]): AuthContext {
  return {
    authenticated: true,
    mode: "bypass",
    identity: { sub: "user-1", email: null, name: null, groups, roles },
  };
}

type RouteHandler = (ctx: never) => Promise<Response> | Response;

function call(
  handler: RouteHandler,
  auth: AuthContext,
  opts: { query?: string; body?: unknown; rawBody?: string } = {},
) {
  const url = new URL(
    `http://localhost:4321/api/collections/${COLLECTION}/connections/${ASSOC_ID}/ingest-files${opts.query ?? ""}`,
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
    params: { id: COLLECTION, assocId: ASSOC_ID },
  } as never);
}

const operator = authed(["operator"]);

beforeEach(() => {
  vi.mocked(getAssociation).mockReset().mockResolvedValue(ingestAssoc);
  vi.mocked(getCollectionSettings)
    .mockReset()
    .mockResolvedValue(makeCollectionSettings({ collectionId: COLLECTION }));
  vi.mocked(listIngestFiles)
    .mockReset()
    .mockResolvedValue({ files: [], total: 0, next_cursor: null });
  vi.mocked(moveFailedFiles).mockReset().mockResolvedValue(3);
});

describe("GET .../ingest-files", () => {
  it("lists failed files by default, for a member", async () => {
    const res = await call(listRoute, authed(["member"]));
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ files: [], total: 0, next_cursor: null });
    expect(listIngestFiles).toHaveBeenCalledWith(ASSOC_ID, "failed", {
      limit: 50,
      cursor: null,
    });
  });

  it("lists dismissed files, clamps the limit and decodes the cursor", async () => {
    const cursor = encodeCursor("2026-12-08T10:00:00.000Z", FILE_A);
    const res = await call(listRoute, operator, {
      query: `?status=abandoned&limit=500&cursor=${cursor}`,
    });
    expect(res.status).toBe(200);
    expect(listIngestFiles).toHaveBeenCalledWith(ASSOC_ID, "abandoned", {
      limit: 200,
      cursor: { updatedAt: "2026-12-08T10:00:00.000Z", id: FILE_A },
    });
  });

  it.each([
    ["?status=itemized", "status must be one of"],
    ["?limit=0", "limit must be a positive integer"],
    ["?cursor=not-a-cursor", "cursor is not valid"],
  ])("refuses %s with a 400", async (query, message) => {
    const res = await call(listRoute, operator, { query });
    expect(res.status).toBe(400);
    expect((await res.json()).error).toContain(message);
    expect(listIngestFiles).not.toHaveBeenCalled();
  });

  it("refuses a deliver association", async () => {
    vi.mocked(getAssociation).mockResolvedValue({ ...ingestAssoc, direction: "deliver" });
    expect((await call(listRoute, operator)).status).toBe(400);
  });

  it("404s an association outside the caller's groups", async () => {
    vi.mocked(getCollectionSettings).mockResolvedValue(
      makeCollectionSettings({ collectionId: COLLECTION, groupId: "weather" }),
    );
    const res = await call(listRoute, authed(["operator"], ["unrelated"]));
    expect(res.status).toBe(404);
  });

  it("never returns raw database text", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    vi.mocked(listIngestFiles).mockRejectedValue(new Error("relation x does not exist"));
    const res = await call(listRoute, operator);
    expect(res.status).toBe(500);
    expect(await res.json()).toEqual({ error: "internal error" });
  });
});

describe.each([
  ["retry", retryRoute, "retried"],
  ["dismiss", dismissRoute, "dismissed"],
] as const)("POST .../ingest-files/%s", (move, route, countKey) => {
  it("moves the selected files and reports the count", async () => {
    const res = await call(route, operator, { body: { file_ids: [FILE_A] } });
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ [countKey]: 3 });
    expect(moveFailedFiles).toHaveBeenCalledWith(ASSOC_ID, move, { file_ids: [FILE_A] });
  });

  it("moves every failed file with { all: true }", async () => {
    const res = await call(route, operator, { body: { all: true } });
    expect(res.status).toBe(200);
    expect(moveFailedFiles).toHaveBeenCalledWith(ASSOC_ID, move, { all: true });
  });

  it.each([
    ["an empty body", {}],
    ["both selections", { all: true, file_ids: [FILE_A] }],
    ["an empty id list", { file_ids: [] }],
    ["a non-uuid id", { file_ids: ["abc"] }],
    ["all: false", { all: false }],
  ])("refuses %s with a 400", async (_label, body) => {
    const res = await call(route, operator, { body });
    expect(res.status).toBe(400);
    expect(moveFailedFiles).not.toHaveBeenCalled();
  });

  it("refuses a body that is not JSON", async () => {
    const res = await call(route, operator, { rawBody: "{not json" });
    expect(res.status).toBe(400);
  });

  it("refuses a deliver association (400) and a disabled one (409)", async () => {
    vi.mocked(getAssociation).mockResolvedValueOnce({ ...ingestAssoc, direction: "deliver" });
    expect((await call(route, operator, { body: { all: true } })).status).toBe(400);
    vi.mocked(getAssociation).mockResolvedValueOnce({ ...ingestAssoc, enabled: false });
    const res = await call(route, operator, { body: { all: true } });
    expect(res.status).toBe(409);
    expect((await res.json()).error).toContain("Enable the association");
    expect(moveFailedFiles).not.toHaveBeenCalled();
  });

  it("is operator-only: a member gets 403", async () => {
    const res = await call(route, authed(["member"]), { body: { all: true } });
    expect(res.status).toBe(403);
    expect(moveFailedFiles).not.toHaveBeenCalled();
  });

  it("404s an association outside the caller's groups", async () => {
    vi.mocked(getCollectionSettings).mockResolvedValue(
      makeCollectionSettings({ collectionId: COLLECTION, groupId: "weather" }),
    );
    const res = await call(route, authed(["operator"], ["unrelated"]), {
      body: { all: true },
    });
    expect(res.status).toBe(404);
  });
});
