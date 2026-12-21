// @vitest-environment node
// (server-side db code — no DOM involved)
import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("@/lib/db/connection", () => ({
  query: vi.fn(),
  getClient: vi.fn(),
}));
vi.mock("@/lib/db/migrate", () => ({
  runMigrations: vi.fn(async () => {}),
}));

import { getClient, query } from "@/lib/db/connection";
import {
  associationDeleteImpact,
  createAssociation,
  deleteAssociation,
  DuplicateAssociationError,
  listAssociations,
  toApiAssociation,
  updateAssociation,
} from "@/lib/associations/storage";

const mockQuery = vi.mocked(query);

const ASSOC_ID = "3a9f1c2e-0000-4000-8000-0000000000a1";

const dbRow = {
  id: ASSOC_ID,
  collection_id: "sentinel-2",
  connection_id: "3a9f1c2e-0000-4000-8000-000000000001",
  direction: "ingest" as const,
  enabled: true,
  config: { source_path: "/out", poll_frequency_seconds: 300 },
  expectation: null,
  flow_stats: { files: 3 },
  created_by: "user-1",
  created_at: new Date("2026-06-01T00:00:00Z"),
  updated_at: new Date("2026-06-02T00:00:00Z"),
  connection_name: "SFTP drop",
  connection_protocol: "sftp" as const,
  connection_status: "ok" as const,
  connection_group_id: "earth-observation",
};

beforeEach(() => {
  mockQuery.mockReset();
  mockQuery.mockResolvedValue({ rows: [dbRow], rowCount: 1 } as never);
});

describe("listAssociations", () => {
  it("LEFT JOINs the connection and scopes by collection_id", async () => {
    await listAssociations("sentinel-2");
    const [sql, params] = mockQuery.mock.calls[0];
    expect(sql).toMatch(/LEFT JOIN stac_higher\.connections/);
    expect(sql).toMatch(/WHERE cc\.collection_id = \$1/);
    expect(params).toEqual(["sentinel-2"]);
  });

  it("exposes the connection group id internally but strips it from the API shape", async () => {
    const [withGroup] = await listAssociations("sentinel-2");
    expect(withGroup.connectionGroupId).toBe("earth-observation");
    const api = toApiAssociation(withGroup);
    expect(api).not.toHaveProperty("connectionGroupId");
    expect(api.connection).toEqual({
      name: "SFTP drop",
      protocol: "sftp",
      status: "ok",
    });
    expect(api.flow_stats).toEqual({ files: 3 });
  });
});

describe("updateAssociation", () => {
  it("never writes flow_stats and always bumps updated_at", async () => {
    mockQuery
      .mockResolvedValueOnce({ rows: [{ id: ASSOC_ID }], rowCount: 1 } as never)
      .mockResolvedValueOnce({ rows: [dbRow], rowCount: 1 } as never);
    await updateAssociation(ASSOC_ID, { enabled: false });
    const [sql] = mockQuery.mock.calls[0];
    expect(sql).not.toMatch(/flow_stats/);
    expect(sql).toMatch(/updated_at = now\(\)/);
    expect(sql).toMatch(/enabled = \$1/);
  });

  it("serializes config as JSON", async () => {
    mockQuery
      .mockResolvedValueOnce({ rows: [{ id: ASSOC_ID }], rowCount: 1 } as never)
      .mockResolvedValueOnce({ rows: [dbRow], rowCount: 1 } as never);
    await updateAssociation(ASSOC_ID, {
      config: {
        source_path: "/out",
        include: [],
        exclude: [],
        poll_frequency_seconds: 300,
        settle: "auto" as const,
        storage_mode: "copy",
        grouping: { rule: "none", timeout_seconds: 900, on_timeout: "ingest_partial", item_id: "stem" },
        metadata: { strategy: "raster_auto", defaults: {} },
        post_ingest: "leave",
      },
    });
    const [, params] = mockQuery.mock.calls[0];
    expect(typeof (params as unknown[])[0]).toBe("string");
    expect((params as string[])[0]).toContain("source_path");
  });
});

describe("createAssociation", () => {
  it("maps a unique-violation (23505) to DuplicateAssociationError", async () => {
    mockQuery.mockReset();
    mockQuery.mockRejectedValueOnce({ code: "23505" });
    await expect(
      createAssociation({
        collectionId: "sentinel-2",
        connectionId: dbRow.connection_id,
        direction: "ingest",
        enabled: true,
        config: {
          source_path: "/out",
          include: [],
          exclude: [],
          poll_frequency_seconds: 300,
          settle: "auto" as const,
        storage_mode: "copy",
          grouping: { rule: "none", timeout_seconds: 900, on_timeout: "ingest_partial", item_id: "stem" },
          metadata: { strategy: "raster_auto", defaults: {} },
          post_ingest: "leave",
        },
        expectation: null,
        createdBy: "user-1",
      }),
    ).rejects.toBeInstanceOf(DuplicateAssociationError);
  });
});

describe("deleteAssociation (#219 bulk bounds)", () => {
  function mockClient(respond: (sql: string) => { rows: unknown[]; rowCount: number }) {
    const client = {
      query: vi.fn(async (sql: string) => respond(String(sql))),
      release: vi.fn(),
    };
    vi.mocked(getClient).mockReset().mockResolvedValue(client as never);
    return client;
  }

  it("scans and soft-deletes under the bulk statement and lock limits", async () => {
    mockQuery.mockReset().mockResolvedValue({ rows: [], rowCount: 0 } as never);
    const client = mockClient((sql) => {
      if (sql.includes("SELECT DISTINCT")) {
        return { rows: [{ collection_id: "sentinel-2", item_id: "i-1" }], rowCount: 1 };
      }
      if (sql.startsWith("UPDATE stac_higher.collection_connections")) {
        return { rows: [], rowCount: 1 };
      }
      return { rows: [], rowCount: 0 };
    });

    await expect(deleteAssociation(ASSOC_ID)).resolves.toBe(true);

    const sql = client.query.mock.calls.map(([q]) => String(q));
    expect(sql.slice(0, 2)).toEqual([
      "BEGIN READ ONLY",
      "SET LOCAL statement_timeout = '10min'",
    ]);
    expect(sql.slice(4, 7)).toEqual([
      "BEGIN",
      "SET LOCAL statement_timeout = '10min'",
      "SET LOCAL lock_timeout = '10s'",
    ]);
    expect(sql[7]).toContain("UPDATE stac_higher.ingest_files");
    expect(sql.at(-1)).toBe("COMMIT");
    expect(
      mockQuery.mock.calls.filter(([q]) => String(q).includes("pgstac.delete_item")),
    ).toHaveLength(1);
  });

  it("counts its impact under the bulk statement limit", async () => {
    const client = mockClient((sql) =>
      sql.includes("reference_items")
        ? {
            rows: [{ ingest_files: "9", delivery_log: "2", reference_items: "4" }],
            rowCount: 1,
          }
        : { rows: [], rowCount: 0 },
    );

    await expect(associationDeleteImpact(ASSOC_ID)).resolves.toEqual({
      history: { ingest_files: 9, delivery_log: 2 },
      reference_items: 4,
    });
    expect(client.query.mock.calls[1]?.[0]).toBe("SET LOCAL statement_timeout = '10min'");
  });
});
