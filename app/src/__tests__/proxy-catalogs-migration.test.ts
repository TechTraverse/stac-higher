// @vitest-environment node
/** Migration 035 shape (#265): the server-held list of proxy-reachable catalogs. */
import { describe, it, expect } from "vitest";
import { migrationEntry, migrationSource } from "./helpers/migration-source";

const sql = migrationEntry("035_proxy_catalogs");

describe("migration 035 (proxy catalogs)", () => {
  it("exists, after 034", () => {
    expect(migrationSource.indexOf('"035_proxy_catalogs"')).toBeGreaterThan(
      migrationSource.indexOf('"034_ingest_abandoned"'),
    );
  });

  it("creates a global table with a unique url", () => {
    expect(sql).toContain("CREATE TABLE IF NOT EXISTS stac_higher.proxy_catalogs");
    expect(sql).toMatch(/id uuid PRIMARY KEY DEFAULT gen_random_uuid\(\)/);
    expect(sql).toMatch(/url text NOT NULL UNIQUE/);
    expect(sql).toContain("created_by text NOT NULL");
    expect(sql).toContain("created_at timestamptz NOT NULL DEFAULT now()");
    // global: not per-user, not per-group
    expect(sql).not.toContain("group_id");
  });

  it("checks the stored url is a normalized http(s) origin + path", () => {
    expect(sql).toMatch(/CHECK\s*\(\s*url ~ '\^https\?:\/\//);
  });
});
