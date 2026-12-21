// @vitest-environment node
// (server-side db code — no DOM involved)
/**
 * #252: the SQL behind the given-up-changes list and the replay / dismiss
 * verbs. The DB layer is mocked: what is under test is the statement each
 * call sends (one collection, open rows only, the right transition).
 */
import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("@/lib/db/connection", () => ({ query: vi.fn(), getClient: vi.fn() }));
vi.mock("@/lib/db/migrate", () => ({ runMigrations: vi.fn(async () => {}) }));

import { query } from "@/lib/db/connection";
import { listDeadLetters, moveDeadLetters } from "@/lib/dispatch/dead-letters";

const mockQuery = vi.mocked(query);
const COLLECTION = "sentinel-2";
const ROW_A = "3a9f1c2e-0000-4000-8000-0000000000d1";
const ROW_B = "3a9f1c2e-0000-4000-8000-0000000000d2";

beforeEach(() => {
  mockQuery.mockReset();
});

describe("moveDeadLetters", () => {
  it("replay: flags open, not yet flagged rows of the collection with the actor", async () => {
    mockQuery.mockResolvedValue({ rows: [{ id: ROW_A }], rowCount: 1 } as never);

    await expect(moveDeadLetters(COLLECTION, "replay", { all: true }, "user-1")).resolves.toBe(1);

    const [sql, params] = mockQuery.mock.calls[0]!;
    expect(sql).toContain("UPDATE stac_higher.dispatch_dead_letters d");
    expect(sql).toContain("replay_requested_at = now()");
    expect(sql).toContain("replay_requested_by = $2");
    expect(sql).toContain("d.collection_id = $1");
    expect(sql).toContain("d.resolved_at IS NULL");
    // A row already flagged keeps its first request (and its claim).
    expect(sql).toContain("d.replay_requested_at IS NULL");
    expect(sql).not.toContain("ANY(");
    expect(sql).not.toContain("resolution");
    expect(params).toEqual([COLLECTION, "user-1"]);
  });

  it("replay: narrows to the selected ids", async () => {
    mockQuery.mockResolvedValue({ rows: [], rowCount: 2 } as never);

    await expect(
      moveDeadLetters(COLLECTION, "replay", { ids: [ROW_A, ROW_B] }, "user-1"),
    ).resolves.toBe(2);

    const [sql, params] = mockQuery.mock.calls[0]!;
    expect(sql).toContain("d.id = ANY($2::uuid[])");
    expect(sql).toContain("replay_requested_by = $3");
    expect(params).toEqual([COLLECTION, [ROW_A, ROW_B], "user-1"]);
  });

  it("dismiss: resolves open rows as dismissed and clears any replay request", async () => {
    mockQuery.mockResolvedValue({ rows: [], rowCount: 4 } as never);

    await expect(
      moveDeadLetters(COLLECTION, "dismiss", { ids: [ROW_A] }, "user-1"),
    ).resolves.toBe(4);

    const [sql, params] = mockQuery.mock.calls[0]!;
    expect(sql).toContain("resolved_at = now()");
    expect(sql).toContain("resolution = 'dismissed'");
    expect(sql).toContain("replay_requested_at = NULL");
    expect(sql).toContain("replay_claimed_at = NULL");
    expect(sql).toContain("d.collection_id = $1");
    expect(sql).toContain("d.resolved_at IS NULL");
    expect(sql).toContain("d.id = ANY($2::uuid[])");
    // Who dismissed it is in audit_log, not on the row.
    expect(params).toEqual([COLLECTION, [ROW_A]]);
  });

  it("falls back to the returned rows when the driver gives no rowCount", async () => {
    mockQuery.mockResolvedValue({ rows: [{ id: ROW_A }, { id: ROW_B }], rowCount: null } as never);
    await expect(moveDeadLetters(COLLECTION, "dismiss", { all: true }, "user-1")).resolves.toBe(2);
  });
});

describe("listDeadLetters", () => {
  const row = {
    id: ROW_A,
    event_id: "9007199254740993",
    collection_id: COLLECTION,
    item_id: "S2A_1",
    op: "insert",
    occurred_at: new Date("2026-12-15T09:00:00.000Z"),
    parts: ["deliveries"],
    reason: "retry_cap",
    error: "PoolTimeout",
    attempts: 17,
    first_failed_at: new Date("2026-12-15T10:05:00.000Z"),
    last_failed_at: new Date("2026-12-15T10:05:00.000Z"),
    replay_requested_at: null,
    replay_requested_by: null,
    resolved_at: null,
    resolution: null,
  };

  it("pages one collection's open rows, latest failure first, with the total", async () => {
    mockQuery
      .mockResolvedValueOnce({ rows: [row], rowCount: 1 } as never)
      .mockResolvedValueOnce({ rows: [{ total: "12" }], rowCount: 1 } as never);

    const listing = await listDeadLetters(COLLECTION, "open", { limit: 10 });

    const [pageSql, pageParams] = mockQuery.mock.calls[0]!;
    expect(pageSql).toContain("FROM stac_higher.dispatch_dead_letters d");
    expect(pageSql).toContain("d.collection_id = $1 AND d.resolved_at IS NULL");
    expect(pageSql).toContain("ORDER BY d.last_failed_at DESC, d.id DESC");
    expect(pageParams).toEqual([COLLECTION, 10]);
    const [countSql, countParams] = mockQuery.mock.calls[1]!;
    expect(countSql).toContain("d.collection_id = $1 AND d.resolved_at IS NULL");
    expect(countParams).toEqual([COLLECTION]);

    expect(listing.total).toBe(12);
    expect(listing.dead_letters).toEqual([
      {
        ...row,
        // a bigint id survives as a string
        event_id: "9007199254740993",
        occurred_at: "2026-12-15T09:00:00.000Z",
        first_failed_at: "2026-12-15T10:05:00.000Z",
        last_failed_at: "2026-12-15T10:05:00.000Z",
      },
    ]);
  });

  it("lists resolved rows with the opposite filter and a default page of 50", async () => {
    mockQuery
      .mockResolvedValueOnce({ rows: [], rowCount: 0 } as never)
      .mockResolvedValueOnce({ rows: [], rowCount: 0 } as never);

    await expect(listDeadLetters(COLLECTION, "resolved")).resolves.toEqual({
      dead_letters: [],
      total: 0,
    });
    expect(mockQuery.mock.calls[0]![0]).toContain("d.resolved_at IS NOT NULL");
    expect(mockQuery.mock.calls[0]![1]).toEqual([COLLECTION, 50]);
  });
});
