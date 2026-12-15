// @vitest-environment node
/**
 * Migration 037 shape (#226): partial indexes for the pipeline's every-minute
 * reads of `ingest_files` and `delivery_log`.
 *
 * Text pins only. Whether each query can use its index is checked against a
 * real Postgres by the pipeline's `tests/test_integration_record_tables.py`.
 */
import { describe, it, expect } from "vitest";
import { INGEST_FILE_STATUSES } from "@/lib/associations/ingest-status";
import { migrationEntry, migrationSource, normalizeSql } from "./helpers/migration-source";

const NAME = "037_record_table_status_indexes";
const entry = migrationEntry(NAME);
/** The entry's SQL only, between its backticks: its comment mentions
 * CONCURRENTLY (the SQL must not), and `migrationEntry` runs on into the next
 * entry's leading comment once there is one. */
const sqlStart = entry.indexOf("sql: `") + "sql: `".length;
const sql = normalizeSql(entry.slice(sqlStart, entry.indexOf("`", sqlStart))).trim();

/** `'a', 'b'` → ["a", "b"]. */
function statuses(list: string): string[] {
  return [...list.matchAll(/'([a-z]+)'/g)].map((m) => m[1]);
}

/** The status list of one index's WHERE clause. */
function predicateOf(index: string): string[] {
  const match = sql.match(
    new RegExp(`${index} ON [^;]*? WHERE status (?:IN \\(([^)]*)\\)|= ('[a-z]+'))`),
  );
  if (!match) throw new Error(`no partial predicate found for ${index}`);
  return statuses(match[1] ?? match[2]);
}

describe("migration 037 (record-table status indexes)", () => {
  it("exists, after 035", () => {
    expect(migrationSource.indexOf(`"${NAME}"`)).toBeGreaterThan(
      migrationSource.indexOf('"035_proxy_catalogs"'),
    );
  });

  it("creates the two ingest_files indexes", () => {
    expect(sql).toContain(
      "CREATE INDEX IF NOT EXISTS ingest_files_stalled_idx ON stac_higher.ingest_files (status, updated_at) WHERE status IN ('fetching', 'stored', 'extracting', 'failed');",
    );
    expect(sql).toContain(
      "CREATE INDEX IF NOT EXISTS ingest_files_link_status_idx ON stac_higher.ingest_files (association_id, status) WHERE status IN ('settled', 'failed');",
    );
  });

  it("creates the three delivery_log indexes", () => {
    expect(sql).toContain(
      "CREATE INDEX IF NOT EXISTS delivery_log_stalled_idx ON stac_higher.delivery_log (updated_at) WHERE status IN ('pending', 'delivering');",
    );
    expect(sql).toContain(
      "CREATE INDEX IF NOT EXISTS delivery_log_outstanding_idx ON stac_higher.delivery_log (association_id, (COALESCE(item_created_at, created_at))) WHERE status IN ('pending', 'delivering', 'failed');",
    );
    expect(sql).toContain(
      "CREATE INDEX IF NOT EXISTS delivery_log_dead_idx ON stac_higher.delivery_log (association_id) WHERE status = 'dead';",
    );
  });

  it("is re-runnable and creates nothing else", () => {
    const creates = sql.match(/CREATE [A-Z ]*INDEX/g) ?? [];
    expect(creates).toHaveLength(5);
    expect(sql.match(/CREATE INDEX IF NOT EXISTS/g)).toHaveLength(5);
    expect(sql).not.toMatch(/DROP |ALTER |CREATE TABLE/);
  });

  it("does not build concurrently: pending migrations share one transaction", () => {
    expect(sql).not.toContain("CONCURRENTLY");
  });

  it("bounds the lock wait first and resets it last (the 029 pattern)", () => {
    const set = sql.indexOf("SET LOCAL lock_timeout = '10s';");
    const reset = sql.indexOf("SET LOCAL lock_timeout TO DEFAULT;");
    expect(set).toBeGreaterThan(-1);
    expect(set).toBeLessThan(sql.indexOf("CREATE INDEX"));
    expect(reset).toBeGreaterThan(sql.lastIndexOf("CREATE INDEX"));
    expect(sql.endsWith("SET LOCAL lock_timeout TO DEFAULT;")).toBe(true);
  });

  it("every index is partial and leaves the finished statuses out", () => {
    for (const index of ["ingest_files_stalled_idx", "ingest_files_link_status_idx"]) {
      const listed = predicateOf(index);
      for (const status of listed) expect(INGEST_FILE_STATUSES).toContain(status);
      expect(listed).not.toContain("itemized");
      expect(listed).not.toContain("abandoned");
    }
    const deliveryCheck = statuses(
      normalizeSql(migrationEntry("008_delivery_log")).match(/CHECK \(status IN \(([^)]*)\)\)/)![1],
    );
    for (const index of [
      "delivery_log_stalled_idx",
      "delivery_log_outstanding_idx",
      "delivery_log_dead_idx",
    ]) {
      const listed = predicateOf(index);
      for (const status of listed) expect(deliveryCheck).toContain(status);
      expect(listed).not.toContain("delivered");
    }
  });
});
