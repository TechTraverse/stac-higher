// @vitest-environment node
// (server-side routes — no DOM involved)
import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("@/lib/associations/storage", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/lib/associations/storage")>();
  return {
    ...actual,
    listAssociations: vi.fn(),
    getAssociation: vi.fn(),
    createAssociation: vi.fn(),
    updateAssociation: vi.fn(),
    deleteAssociation: vi.fn(),
    associationDeleteImpact: vi.fn(),
  };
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
vi.mock("@/lib/connections/storage", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/lib/connections/storage")>();
  return { ...actual, getConnection: vi.fn() };
});
vi.mock("@/lib/processes/storage", () => ({ getProcess: vi.fn() }));

import {
  associationDeleteImpact,
  createAssociation,
  deleteAssociation,
  getAssociation,
  listAssociations,
  updateAssociation,
} from "@/lib/associations/storage";
import type { AssociationWithGroup } from "@/lib/associations/storage";
import { getCollectionSettings } from "@/lib/collections/settings";
import { makeCollectionSettings } from "./helpers/settings-fixtures";
import { getConnection } from "@/lib/connections/storage";
import type { ApiConnection } from "@/lib/connections/storage";
import { getProcess } from "@/lib/processes/storage";
import { DuplicateAssociationError } from "@/lib/associations/storage";
import {
  GET as listRoute,
  POST as createRoute,
} from "@/pages/api/collections/[id]/connections/index";
import {
  GET as getRoute,
  PUT as putRoute,
  DELETE as deleteRoute,
} from "@/pages/api/collections/[id]/connections/[assocId]";
import { GET as impactRoute } from "@/pages/api/collections/[id]/connections/[assocId]/impact";
import type { AuthContext, CanonicalRole } from "@/lib/auth/types";

const COLLECTION = "sentinel-2";
const CONN_ID = "3a9f1c2e-0000-4000-8000-000000000001";
const ASSOC_ID = "3a9f1c2e-0000-4000-8000-0000000000a1";
const EO = "earth-observation";

const assoc: AssociationWithGroup = {
  id: ASSOC_ID,
  collection_id: COLLECTION,
  connection_id: CONN_ID,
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

const s3Connection = {
  id: CONN_ID,
  protocol: "s3",
  group_id: EO,
} as unknown as ApiConnection;

function authed(roles: CanonicalRole[], groups = [EO]): AuthContext {
  return {
    authenticated: true,
    mode: "bypass",
    identity: { sub: "user-1", email: null, name: null, groups, roles },
  };
}

const anonymous: AuthContext = {
  authenticated: false,
  mode: "oidc",
  identity: null,
};

type RouteHandler = (ctx: never) => Promise<Response> | Response;

function call(
  handler: RouteHandler,
  auth: AuthContext,
  opts: { params?: Record<string, string>; body?: unknown; method?: string } = {},
) {
  const url = new URL(
    `http://localhost:4321/api/collections/${COLLECTION}/connections`,
  );
  const request =
    opts.body === undefined
      ? new Request(url, { method: opts.method ?? "GET" })
      : new Request(url, {
          method: opts.method ?? "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(opts.body),
        });
  return handler({
    url,
    locals: { auth },
    request,
    params: opts.params ?? { id: COLLECTION },
  } as never);
}

const unowned = makeCollectionSettings({ collectionId: COLLECTION });

const ASSOC_IMPACT = {
  history: { ingest_files: 5, delivery_log: 2 },
  reference_items: 1,
};

const validCreateBody = {
  connection_id: CONN_ID,
  direction: "ingest",
  config: { source_path: "/out" },
};

beforeEach(() => {
  vi.mocked(listAssociations).mockReset().mockResolvedValue([assoc]);
  vi.mocked(getAssociation).mockReset().mockResolvedValue(assoc);
  vi.mocked(createAssociation).mockReset().mockResolvedValue(assoc);
  vi.mocked(updateAssociation).mockReset().mockResolvedValue(assoc);
  vi.mocked(deleteAssociation).mockReset().mockResolvedValue(true);
  vi.mocked(associationDeleteImpact).mockReset().mockResolvedValue(ASSOC_IMPACT);
  vi.mocked(getCollectionSettings).mockReset().mockResolvedValue(unowned);
  vi.mocked(getConnection).mockReset().mockResolvedValue(s3Connection);
});

describe("GET /api/collections/[id]/connections", () => {
  it("rejects anonymous with the guard's 401 shape", async () => {
    const res = await call(listRoute, anonymous);
    expect(res.status).toBe(401);
    expect((await res.json()).code).toBe("unauthenticated");
  });

  it("returns associations without leaking the connection group id", async () => {
    const res = await call(listRoute, authed(["operator"]));
    expect(res.status).toBe(200);
    const body = await res.json();
    expect(body.associations).toHaveLength(1);
    expect(body.associations[0]).not.toHaveProperty("connectionGroupId");
    expect(body.associations[0].connection.protocol).toBe("s3");
  });

  it("shows a member an owned collection's rows via their connection group", async () => {
    // Collection owned by another group → not a manager; visible only because
    // the association's connection is in the member's group.
    vi.mocked(getCollectionSettings).mockResolvedValue({
      ...unowned,
      groupId: "weather",
    });
    const res = await call(listRoute, authed(["member"], [EO]));
    expect(res.status).toBe(200);
    expect((await res.json()).associations).toHaveLength(1);
  });

  it("hides rows a caller can neither manage nor own the connection for", async () => {
    vi.mocked(getCollectionSettings).mockResolvedValue({
      ...unowned,
      groupId: "weather",
    });
    const res = await call(listRoute, authed(["member"], ["unrelated"]));
    expect(res.status).toBe(200);
    expect((await res.json()).associations).toHaveLength(0);
  });
});

describe("POST /api/collections/[id]/connections", () => {
  it("rejects anonymous (401) and members (403)", async () => {
    expect((await call(createRoute, anonymous, { body: validCreateBody })).status).toBe(401);
    const res = await call(createRoute, authed(["member"]), { body: validCreateBody });
    expect(res.status).toBe(403);
    expect(createAssociation).not.toHaveBeenCalled();
  });

  it("lets an operator create an ingest association on an unowned collection", async () => {
    const res = await call(createRoute, authed(["operator"]), { body: validCreateBody });
    expect(res.status).toBe(201);
    expect(createAssociation).toHaveBeenCalledOnce();
    const body = await res.json();
    expect(body).not.toHaveProperty("connectionGroupId");
  });

  it("rejects managing a collection owned by another group", async () => {
    vi.mocked(getCollectionSettings).mockResolvedValue({
      ...unowned,
      groupId: "weather",
    });
    const res = await call(createRoute, authed(["operator"], [EO]), {
      body: validCreateBody,
    });
    expect(res.status).toBe(403);
    expect(createAssociation).not.toHaveBeenCalled();
  });

  it("rejects a connection the caller cannot use (400)", async () => {
    vi.mocked(getConnection).mockResolvedValue(null);
    const res = await call(createRoute, authed(["operator"]), { body: validCreateBody });
    expect(res.status).toBe(400);
    expect(createAssociation).not.toHaveBeenCalled();
  });

  it("allows reference mode for an s3 connection", async () => {
    const res = await call(createRoute, authed(["operator"]), {
      body: { ...validCreateBody, config: { source_path: "/out", storage_mode: "reference" } },
    });
    expect(res.status).toBe(201);
  });

  it("rejects reference mode for a non-s3 connection (400)", async () => {
    vi.mocked(getConnection).mockResolvedValue({
      ...s3Connection,
      protocol: "sftp",
    } as ApiConnection);
    const res = await call(createRoute, authed(["operator"]), {
      body: { ...validCreateBody, config: { source_path: "/out", storage_mode: "reference" } },
    });
    expect(res.status).toBe(400);
    expect(createAssociation).not.toHaveBeenCalled();
  });

  it("refuses a registry connection as a data flow (C-1: it holds pull credentials, not files)", async () => {
    vi.mocked(getConnection).mockResolvedValue({ ...s3Connection, protocol: "registry" } as ApiConnection);
    const res = await call(createRoute, authed(["operator"]), { body: validCreateBody });
    expect(res.status).toBe(400);
    expect((await res.json()).error).toMatch(/registry connection/);
    expect(createAssociation).not.toHaveBeenCalled();
  });

  it("maps a duplicate association to 409", async () => {
    vi.mocked(createAssociation).mockRejectedValue(new DuplicateAssociationError());
    const res = await call(createRoute, authed(["operator"]), { body: validCreateBody });
    expect(res.status).toBe(409);
  });

  it("rejects an invalid body (400)", async () => {
    const res = await call(createRoute, authed(["operator"]), {
      body: { connection_id: CONN_ID, direction: "ingest", config: {} },
    });
    expect(res.status).toBe(400);
    expect(createAssociation).not.toHaveBeenCalled();
  });

  it("rejects a delivery association with the reserved message (400)", async () => {
    const res = await call(createRoute, authed(["operator"]), {
      body: { ...validCreateBody, direction: "deliver" },
    });
    expect(res.status).toBe(400);
  });

  it("creates a delivery association (operator)", async () => {
    const res = await call(createRoute, authed(["operator"]), {
      body: {
        connection_id: CONN_ID,
        direction: "deliver",
        config: { path_template: "{collection}/{item_id}/{filename}" },
      },
    });
    expect(res.status).toBe(201);
    expect(createAssociation).toHaveBeenCalledOnce();
  });
});

describe("/api/collections/[id]/connections/[assocId]", () => {
  const params = { id: COLLECTION, assocId: ASSOC_ID };

  it("GET returns a visible association to an operator", async () => {
    const res = await call(getRoute, authed(["operator"]), { params });
    expect(res.status).toBe(200);
    expect((await res.json()).id).toBe(ASSOC_ID);
  });

  it("GET 404s a non-uuid assoc id", async () => {
    const res = await call(getRoute, authed(["operator"]), {
      params: { id: COLLECTION, assocId: "nope" },
    });
    expect(res.status).toBe(404);
  });

  it("GET 404s when the association belongs to a different collection", async () => {
    const res = await call(getRoute, authed(["operator"]), {
      params: { id: "other-collection", assocId: ASSOC_ID },
    });
    expect(res.status).toBe(404);
  });

  it("GET 404s an association the caller cannot see", async () => {
    vi.mocked(getCollectionSettings).mockResolvedValue({
      ...unowned,
      groupId: "weather",
    });
    const res = await call(getRoute, authed(["member"], ["unrelated"]), { params });
    expect(res.status).toBe(404);
  });

  it("PUT updates an association for an operator", async () => {
    const res = await call(putRoute, authed(["operator"]), {
      params,
      method: "PUT",
      body: { enabled: false },
    });
    expect(res.status).toBe(200);
    expect(updateAssociation).toHaveBeenCalledOnce();
  });

  it("PUT rejects members (403)", async () => {
    const res = await call(putRoute, authed(["member"]), {
      params,
      method: "PUT",
      body: { enabled: false },
    });
    expect(res.status).toBe(403);
    expect(updateAssociation).not.toHaveBeenCalled();
  });

  it("PUT validates config against the row's direction (I-39)", async () => {
    // An ingest-shaped config on a deliver row must 400, not stall the pipeline.
    vi.mocked(getAssociation).mockResolvedValue({
      ...assoc,
      direction: "deliver",
      config: { path_template: "{filename}" },
    });
    const res = await call(putRoute, authed(["operator"]), {
      params,
      method: "PUT",
      body: { config: { source_path: "/out" } },
    });
    expect(res.status).toBe(400);
    expect(updateAssociation).not.toHaveBeenCalled();
  });

  it("PUT accepts a delivery config on a deliver row", async () => {
    vi.mocked(getAssociation).mockResolvedValue({
      ...assoc,
      direction: "deliver",
      config: { path_template: "{filename}" },
    });
    const res = await call(putRoute, authed(["operator"]), {
      params,
      method: "PUT",
      body: { config: { path_template: "{collection}/{item_id}/{filename}" } },
    });
    expect(res.status).toBe(200);
    expect(updateAssociation).toHaveBeenCalledOnce();
  });

  it("PUT rejects reference mode against a non-s3 connection (400)", async () => {
    vi.mocked(getConnection).mockResolvedValue({
      ...s3Connection,
      protocol: "sftp",
    } as ApiConnection);
    const res = await call(putRoute, authed(["operator"]), {
      params,
      method: "PUT",
      body: { config: { source_path: "/out", storage_mode: "reference" } },
    });
    expect(res.status).toBe(400);
    expect(updateAssociation).not.toHaveBeenCalled();
  });

  it("DELETE soft-deletes for an operator and returns the impact (ADR 0009)", async () => {
    const res = await call(deleteRoute, authed(["operator"]), {
      params,
      method: "DELETE",
    });
    expect(res.status).toBe(200);
    expect(deleteAssociation).toHaveBeenCalledWith(ASSOC_ID);
    const body = await res.json();
    expect(body.deleted).toBe(true);
    expect(body.impact).toEqual(ASSOC_IMPACT);
  });

  it("DELETE answers a row-lock timeout with a retryable 409 (#219)", async () => {
    vi.mocked(deleteAssociation).mockRejectedValue(
      Object.assign(new Error("canceling statement due to lock timeout"), { code: "55P03" }),
    );
    const res = await call(deleteRoute, authed(["operator"]), {
      params,
      method: "DELETE",
    });
    expect(res.status).toBe(409);
    expect((await res.json()).retryable).toBe(true);
  });

  it("GET /impact returns the counted impact for an operator", async () => {
    const res = await call(impactRoute, authed(["operator"]), { params });
    expect(res.status).toBe(200);
    expect((await res.json()).impact).toEqual(ASSOC_IMPACT);
  });

  it("GET /impact 404s an association the caller cannot see", async () => {
    vi.mocked(getCollectionSettings).mockResolvedValue({
      ...unowned,
      groupId: "weather",
    });
    const res = await call(impactRoute, authed(["operator"], ["unrelated"]), {
      params,
    });
    expect(res.status).toBe(404);
  });
});

describe("link changes need connection-usage rights (#216)", () => {
  const params = { id: COLLECTION, assocId: ASSOC_ID };
  const OUTSIDER = ["unrelated"]; // can manage the (unowned) collection, not the connection
  const deliverRow: AssociationWithGroup = {
    ...assoc,
    direction: "deliver",
    config: { path_template: "{filename}" },
  };
  const put = (auth: AuthContext, body: unknown) =>
    call(putRoute, auth, { params, method: "PUT", body });

  for (const direction of ["deliver", "ingest"] as const) {
    describe(`${direction} link`, () => {
      beforeEach(() => {
        if (direction === "deliver") {
          vi.mocked(getAssociation).mockResolvedValue(deliverRow);
        }
      });
      const config =
        direction === "deliver"
          ? { path_template: "{collection}/{item_id}/{filename}", overwrite: "always" }
          : { source_path: "/elsewhere" };

      it("PUT config by an operator outside the connection's group is 403", async () => {
        const res = await put(authed(["operator"], OUTSIDER), { config });
        expect(res.status).toBe(403);
        expect((await res.json()).code).toBe("forbidden");
        expect(updateAssociation).not.toHaveBeenCalled();
      });

      it("PUT enabled:true or expectation by that operator is 403", async () => {
        expect((await put(authed(["operator"], OUTSIDER), { enabled: true })).status).toBe(403);
        expect(
          (await put(authed(["operator"], OUTSIDER), { expectation: null })).status,
        ).toBe(403);
        expect(updateAssociation).not.toHaveBeenCalled();
      });

      it("PUT config by an in-group operator or an admin passes", async () => {
        expect((await put(authed(["operator"]), { config })).status).toBe(200);
        expect(
          (await put(authed(["admin"], OUTSIDER), { config })).status,
        ).toBe(200);
        expect(updateAssociation).toHaveBeenCalledTimes(2);
      });

      it("PUT enabled:false alone stays allowed for the collection's manager", async () => {
        const res = await put(authed(["operator"], OUTSIDER), { enabled: false });
        expect(res.status).toBe(200);
        expect(updateAssociation).toHaveBeenCalledOnce();
      });

      it("PUT enabled:false together with a config change is 403", async () => {
        const res = await put(authed(["operator"], OUTSIDER), {
          enabled: false,
          config,
        });
        expect(res.status).toBe(403);
        expect(updateAssociation).not.toHaveBeenCalled();
      });

      it("DELETE stays allowed for the collection's manager (stops deliveries, exfiltrates nothing)", async () => {
        const res = await call(deleteRoute, authed(["operator"], OUTSIDER), {
          params,
          method: "DELETE",
        });
        expect(res.status).toBe(200);
        expect(deleteAssociation).toHaveBeenCalledWith(ASSOC_ID);
      });
    });
  }

  it("a link whose connection has no group is usable by admins only", async () => {
    vi.mocked(getAssociation).mockResolvedValue({
      ...deliverRow,
      connectionGroupId: null,
    });
    const config = { path_template: "{filename}" };
    expect((await put(authed(["operator"]), { config })).status).toBe(403);
    expect((await put(authed(["admin"]), { config })).status).toBe(200);
  });
});

describe("extractor strategy on create/update (G-6)", () => {
  const PROC = "5c9f1c2e-0000-4000-8000-0000000000e1";
  const extractorConfig = {
    source_path: "/out",
    metadata: { strategy: "extractor", extractor: { process_id: PROC } },
  };
  const params = { id: COLLECTION, assocId: ASSOC_ID };

  beforeEach(() => {
    vi.mocked(getConnection).mockResolvedValue(s3Connection);
    vi.mocked(getCollectionSettings).mockResolvedValue(unowned);
  });

  it("accepts an extractor the connection's group owns", async () => {
    vi.mocked(getProcess).mockResolvedValue({
      id: PROC,
      kind: "extractor",
      group_id: EO,
    } as never);
    vi.mocked(createAssociation).mockResolvedValue(assoc);
    const res = await call(createRoute, authed(["operator"]), {
      body: { connection_id: CONN_ID, direction: "ingest", config: extractorConfig },
    });
    expect(res.status).toBe(201);
  });

  it("400s when the process is missing or in another group", async () => {
    vi.mocked(getProcess).mockResolvedValue({
      id: PROC,
      kind: "extractor",
      group_id: "other",
    } as never);
    const res = await call(createRoute, authed(["operator"]), {
      body: { connection_id: CONN_ID, direction: "ingest", config: extractorConfig },
    });
    expect(res.status).toBe(400);
    expect(createAssociation).not.toHaveBeenCalled();
  });

  it("409s when the named process is a transform", async () => {
    vi.mocked(getProcess).mockResolvedValue({
      id: PROC,
      kind: "transform",
      group_id: EO,
    } as never);
    const res = await call(createRoute, authed(["operator"]), {
      body: { connection_id: CONN_ID, direction: "ingest", config: extractorConfig },
    });
    expect(res.status).toBe(409);
  });

  it("re-checks on update", async () => {
    vi.mocked(getAssociation).mockResolvedValue(assoc);
    vi.mocked(getProcess).mockResolvedValue({
      id: PROC,
      kind: "transform",
      group_id: EO,
    } as never);
    const res = await call(putRoute, authed(["operator"]), {
      params,
      method: "PUT",
      body: { config: extractorConfig },
    });
    expect(res.status).toBe(409);
    expect(updateAssociation).not.toHaveBeenCalled();
  });
});
