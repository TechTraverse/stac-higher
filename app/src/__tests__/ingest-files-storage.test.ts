// @vitest-environment node
// (server-side db code — no DOM involved)
/**
 * #75: the SQL behind the ingest-files list and the retry / dismiss verbs.
 * The DB layer is mocked: what is under test is the statement each call
 * sends (latest-version rows only, the right move, the keyset page).
 */
import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("@/lib/db/connection", () => ({ query: vi.fn(), getClient: vi.fn() }));
vi.mock("@/lib/db/migrate", () => ({ runMigrations: vi.fn(async () => {}) }));

import { query } from "@/lib/db/connection";
import {
  decodeCursor,
  encodeCursor,
  listIngestFiles,
  moveFailedFiles,
} from "@/lib/associations/ingest-files";

const mockQuery = vi.mocked(query);
const ASSOC = "3a9f1c2e-0000-4000-8000-0000000000a1";
const FILE_A = "3a9f1c2e-0000-4000-8000-0000000000f1";
const FILE_B = "3a9f1c2e-0000-4000-8000-0000000000f2";

const LATEST_ONLY = /NOT EXISTS \(\s*SELECT 1 FROM stac_higher\.ingest_files n\s+WHERE n\.association_id = f\.association_id\s+AND n\.source_path = f\.source_path\s+AND n\.version > f\.version\)/;

function row(id: string, updated: string) {
  return {
    id,
    source_path: `src/${id.slice(-2)}.tif`,
    version: 2,
    status: "failed",
    retries: 3,
    reason: "run exited 1",
    updated_at: new Date(updated),
    extract_run_id: null,
    // what Postgres formats: microseconds a Date would drop
    cursor_ts: updated.replace("Z", ".123456Z"),
  };
}

beforeEach(() => {
  mockQuery.mockReset();
});

describe("moveFailedFiles", () => {
  it("retry: failed → settled with a fresh budget, no stale reason or run stamp", async () => {
    mockQuery.mockResolvedValue({ rows: [{ id: FILE_A }], rowCount: 1 } as never);

    await expect(moveFailedFiles(ASSOC, "retry", { all: true })).resolves.toBe(1);

    const [sql, params] = mockQuery.mock.calls[0]!;
    expect(sql).toContain("UPDATE stac_higher.ingest_files f");
    expect(sql).toMatch(LATEST_ONLY);
    expect(sql).not.toContain("ANY(");
    expect(sql).toContain(
      "extract_run_id = CASE WHEN $4 THEN NULL ELSE f.extract_run_id END",
    );
    expect(params).toEqual([ASSOC, "failed", "settled", true]);
  });

  it("dismiss: failed → abandoned, keeping retries and the reason", async () => {
    mockQuery.mockResolvedValue({ rows: [], rowCount: 2 } as never);

    await expect(
      moveFailedFiles(ASSOC, "dismiss", { file_ids: [FILE_A, FILE_B] }),
    ).resolves.toBe(2);

    const [sql, params] = mockQuery.mock.calls[0]!;
    expect(sql).toMatch(LATEST_ONLY);
    expect(sql).toContain("AND f.id = ANY($5::uuid[])");
    expect(sql).toContain("retries = CASE WHEN $4 THEN 0 ELSE f.retries END");
    expect(sql).toContain("reason = CASE WHEN $4 THEN NULL ELSE f.reason END");
    expect(params).toEqual([ASSOC, "failed", "abandoned", false, [FILE_A, FILE_B]]);
  });
});

describe("listIngestFiles", () => {
  it("pages latest-version files newest first and returns the total", async () => {
    mockQuery.mockImplementation(async (sql: string) =>
      sql.includes("count(*)")
        ? ({ rows: [{ total: "3" }] } as never)
        : ({
            rows: [
              row(FILE_A, "2026-12-08T10:00:00Z"),
              row(FILE_B, "2026-12-08T09:00:00Z"),
              row("3a9f1c2e-0000-4000-8000-0000000000f3", "2026-12-08T08:00:00Z"),
            ],
          } as never),
    );

    const listing = await listIngestFiles(ASSOC, "failed", { limit: 2 });

    expect(listing.total).toBe(3);
    expect(listing.files.map((f) => f.id)).toEqual([FILE_A, FILE_B]);
    expect(listing.files[0]).toMatchObject({
      version: 2,
      retries: 3,
      updated_at: "2026-12-08T10:00:00.000Z",
    });
    // The cursor keeps the microseconds; a Date-built one would skip rows.
    expect(decodeCursor(listing.next_cursor!)).toEqual({
      updatedAt: "2026-12-08T09:00:00.123456Z",
      id: FILE_B,
    });
    const [pageSql, pageParams] = mockQuery.mock.calls.find(
      ([sql]) => !String(sql).includes("count(*)"),
    )!;
    expect(pageSql).toMatch(LATEST_ONLY);
    expect(pageSql).toContain("ORDER BY f.updated_at DESC, f.id DESC");
    expect(pageSql).toContain(`'YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS cursor_ts`);
    expect(pageParams).toEqual([ASSOC, "failed", 3]);
  });

  it("continues after the cursor, and the last page has no cursor", async () => {
    mockQuery.mockImplementation(async (sql: string) =>
      sql.includes("count(*)")
        ? ({ rows: [{ total: "3" }] } as never)
        : ({ rows: [row(FILE_B, "2026-12-08T09:00:00Z")] } as never),
    );

    const listing = await listIngestFiles(ASSOC, "abandoned", {
      limit: 2,
      cursor: { updatedAt: "2026-12-08T10:00:00.000Z", id: FILE_A },
    });

    expect(listing.next_cursor).toBeNull();
    const [pageSql, pageParams] = mockQuery.mock.calls.find(
      ([sql]) => !String(sql).includes("count(*)"),
    )!;
    expect(pageSql).toContain("AND (f.updated_at, f.id) < ($3::timestamptz, $4::uuid)");
    expect(pageParams).toEqual([ASSOC, "abandoned", "2026-12-08T10:00:00.000Z", FILE_A, 3]);
  });
});

describe("cursor", () => {
  it("round-trips and rejects anything else", () => {
    const cursor = encodeCursor("2026-12-08T10:00:00.000Z", FILE_A);
    expect(decodeCursor(cursor)).toEqual({ updatedAt: "2026-12-08T10:00:00.000Z", id: FILE_A });
    expect(decodeCursor("garbage")).toBeNull();
    expect(decodeCursor(Buffer.from('["not a date","x"]').toString("base64url"))).toBeNull();
    expect(decodeCursor(Buffer.from('["2026-12-08T10:00:00Z","not-a-uuid"]').toString("base64url"))).toBeNull();
  });
});
