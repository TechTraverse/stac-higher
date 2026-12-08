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
import { isLockTimeout } from "@/lib/db/bulk";
import {
  connectionDeleteImpact,
  softDeleteConnection,
} from "@/lib/connections/deletion";

const mockQuery = vi.mocked(query);
const mockGetClient = vi.mocked(getClient);
const CONN_ID = "3a9f1c2e-0000-4000-8000-000000000001";

type Rows = { rows: unknown[]; rowCount: number };
const none: Rows = { rows: [], rowCount: 0 };

/** One pooled client shared by every getClient() call. `respond` answers
 * each statement by its SQL; every statement is recorded in order. */
function mockClient(respond: (sql: string) => Rows | Promise<Rows> = () => none) {
  const client = {
    query: vi.fn(async (sql: string) => respond(String(sql))),
    release: vi.fn(),
  };
  mockGetClient.mockResolvedValue(client as never);
  return client;
}

function sqlOf(client: ReturnType<typeof mockClient>): string[] {
  return client.query.mock.calls.map(([sql]) => String(sql));
}

beforeEach(() => {
  mockQuery.mockReset();
  mockGetClient.mockReset();
});

describe("connectionDeleteImpact", () => {
  it("maps the counted blast radius from the three queries", async () => {
    mockQuery.mockImplementation(async (sql: string) => {
      if (sql.includes("GROUP BY direction")) {
        return { rows: [{ direction: "ingest", count: "2" }], rowCount: 1 } as never;
      }
      return none as never;
    });
    mockClient((sql) => {
      if (sql.includes("GROUP BY cc.collection_id")) {
        return { rows: [{ collection_id: "goes-west", items: "3" }], rowCount: 1 };
      }
      if (sql.includes("connection_checks")) {
        return {
          rows: [
            { ingest_files: "12", delivery_log: "4", connection_checks: "2", container_images: "0" },
          ],
          rowCount: 1,
        };
      }
      return none;
    });
    const impact = await connectionDeleteImpact(CONN_ID);
    expect(impact).toEqual({
      associations: { ingest: 2, deliver: 0 },
      reference_items: [{ collection_id: "goes-west", items: 3 }],
      history: { ingest_files: 12, delivery_log: 4, connection_checks: 2 },
      images: 0,
    });
  });

  it("counts the container images pulled with this credential (C-3)", async () => {
    mockQuery.mockResolvedValue(none as never);
    const client = mockClient((sql) =>
      sql.includes("connection_checks")
        ? {
            rows: [
              { ingest_files: "0", delivery_log: "0", connection_checks: "1", container_images: "3" },
            ],
            rowCount: 1,
          }
        : none,
    );
    const impact = await connectionDeleteImpact(CONN_ID);
    expect(impact.images).toBe(3);
    const historySql = sqlOf(client).find((sql) => sql.includes("connection_checks"));
    expect(historySql).toContain(
      "FROM stac_higher.container_images WHERE registry_connection_id = $1",
    );
  });

  it("runs the ingest_files scans under the bulk statement limit (#219)", async () => {
    mockQuery.mockResolvedValue(none as never);
    const client = mockClient();
    await connectionDeleteImpact(CONN_ID);
    const sql = sqlOf(client);
    // Two reads, each its own read-only transaction with the raised limit.
    expect(sql.filter((s) => s === "BEGIN READ ONLY")).toHaveLength(2);
    expect(sql.filter((s) => s === "SET LOCAL statement_timeout = '10min'")).toHaveLength(2);
    expect(client.release).toHaveBeenCalledTimes(2);
  });
});

describe("softDeleteConnection", () => {
  function deleteResponder(
    refs: { collection_id: string; item_id: string }[],
    scrubbed = 1,
  ) {
    return (sql: string): Rows => {
      if (sql.includes("SELECT DISTINCT")) return { rows: refs, rowCount: refs.length };
      if (sql.startsWith("UPDATE stac_higher.connections")) {
        return { rows: [], rowCount: scrubbed };
      }
      return none;
    };
  }

  it("removes reference items, then marks + soft-deletes in one transaction", async () => {
    mockQuery.mockResolvedValue(none as never);
    const client = mockClient(
      deleteResponder([
        { collection_id: "goes-west", item_id: "item-1" },
        { collection_id: "goes-west", item_id: "item-2" },
      ]),
    );

    const deleted = await softDeleteConnection(CONN_ID);
    expect(deleted).toBe(true);

    const itemDeletes = mockQuery.mock.calls.filter(([sql]) =>
      String(sql).includes("pgstac.delete_item"),
    );
    expect(itemDeletes.map((c) => c[1])).toEqual([
      ["item-1", "goes-west"],
      ["item-2", "goes-west"],
    ]);

    const sql = sqlOf(client);
    // #219: the reference scan is a bounded read of its own, before the write.
    expect(sql.slice(0, 2)).toEqual([
      "BEGIN READ ONLY",
      "SET LOCAL statement_timeout = '10min'",
    ]);
    expect(sql[2]).toContain("SELECT DISTINCT");
    expect(sql[3]).toBe("COMMIT");
    const txSql = sql.slice(4);
    expect(txSql[0]).toBe("BEGIN");
    // Bounded, not lifted: a finite statement limit and a lock-wait limit,
    // both transaction-scoped, set before the bulk UPDATE.
    expect(txSql[1]).toBe("SET LOCAL statement_timeout = '10min'");
    expect(txSql[2]).toBe("SET LOCAL lock_timeout = '10s'");
    expect(txSql[3]).toContain("UPDATE stac_higher.ingest_files");
    expect(txSql.at(-1)).toBe("COMMIT");
    const scrub = txSql.find((s) => s.includes("UPDATE stac_higher.connections"));
    // The soft delete must scrub every secret and leave listings via deleted_at.
    expect(scrub).toContain("deleted_at = now()");
    expect(scrub).toContain("credentials = NULL");
    expect(scrub).toContain("host_key = NULL");
    expect(scrub).toContain("host_key_pinned_at = NULL");
    expect(txSql.some((s) => s.includes("reference_removed_at = now()"))).toBe(true);
    expect(
      txSql.some((s) => s.includes("UPDATE stac_higher.collection_connections")),
    ).toBe(true);
    expect(client.release).toHaveBeenCalledTimes(2);
  });

  it("tolerates a failing pgstac.delete_item (item already gone)", async () => {
    mockQuery.mockImplementation(async (sql: string) => {
      if (String(sql).includes("pgstac.delete_item")) throw new Error("not found");
      return none as never;
    });
    mockClient(deleteResponder([{ collection_id: "goes-west", item_id: "gone" }]));
    await expect(softDeleteConnection(CONN_ID)).resolves.toBe(true);
  });

  it("returns false when no live connection matched", async () => {
    mockQuery.mockResolvedValue(none as never);
    mockClient(deleteResponder([], 0));
    await expect(softDeleteConnection(CONN_ID)).resolves.toBe(false);
  });

  it("rolls back and rethrows a row-lock timeout for the route to map (#219)", async () => {
    mockQuery.mockResolvedValue(none as never);
    const lockTimeout = Object.assign(
      new Error("canceling statement due to lock timeout"),
      { code: "55P03" },
    );
    const respond = deleteResponder([]);
    const client = mockClient((sql) => {
      if (sql.startsWith("UPDATE stac_higher.ingest_files")) throw lockTimeout;
      return respond(sql);
    });

    await expect(softDeleteConnection(CONN_ID)).rejects.toBe(lockTimeout);
    expect(isLockTimeout(lockTimeout)).toBe(true);
    const sql = sqlOf(client);
    expect(sql.at(-1)).toBe("ROLLBACK");
    expect(sql.some((s) => s.startsWith("UPDATE stac_higher.connections"))).toBe(false);
    expect(client.release).toHaveBeenCalledTimes(2);
  });
});
