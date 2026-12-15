// @vitest-environment node
/**
 * Migration 036 shape (#252): the stored record of catalog changes the
 * pipeline's dispatcher gave up on, plus the route gate for its two verbs.
 * The CHECK lists are pinned against the cross-runtime fixture in
 * contract-fixtures.test.ts.
 */
import { describe, it, expect } from "vitest";
import { matchGatedRoute } from "@/lib/authz/permissions";
import { migrationEntry, migrationSource } from "./helpers/migration-source";

const sql = migrationEntry("036_dispatch_dead_letters");

describe("migration 036 (dispatch dead letters)", () => {
  it("exists, after 035", () => {
    expect(migrationSource.indexOf('"036_dispatch_dead_letters"')).toBeGreaterThan(
      migrationSource.indexOf('"035_proxy_catalogs"'),
    );
  });

  it("creates one row per given-up event, holding the change itself", () => {
    expect(sql).toContain("CREATE TABLE IF NOT EXISTS stac_higher.dispatch_dead_letters");
    expect(sql).toMatch(/id uuid PRIMARY KEY DEFAULT gen_random_uuid\(\)/);
    // The pipeline's upsert is ON CONFLICT (event_id).
    expect(sql).toMatch(/event_id bigint NOT NULL UNIQUE/);
    expect(sql).toContain("collection_id text NOT NULL");
    expect(sql).toContain("item_id text NOT NULL");
    expect(sql).toContain("op text NOT NULL CHECK (op IN ('insert', 'update', 'delete'))");
    expect(sql).toContain("occurred_at timestamptz");
    expect(sql).toMatch(/attempts integer NOT NULL DEFAULT 1/);
  });

  it("has no foreign key to the partitioned outbox", () => {
    expect(sql).not.toMatch(/REFERENCES/);
  });

  it("carries the replay request, the pipeline's claim and the resolution", () => {
    for (const column of [
      "replay_requested_at timestamptz",
      "replay_requested_by text",
      "replay_claimed_at timestamptz",
      "resolved_at timestamptz",
    ]) {
      expect(sql).toContain(column);
    }
    // resolved_at and resolution are set together.
    expect(sql).toContain("CHECK ((resolved_at IS NULL) = (resolution IS NULL))");
    // Postgres names the column's own CHECK `<table>_resolution_check`; a
    // table constraint of that name fails the CREATE TABLE (42710), and with
    // it every pending migration.
    expect(sql).not.toContain("CONSTRAINT dispatch_dead_letters_resolution_check");
  });

  it("indexes the open rows per collection and the flagged rows", () => {
    expect(sql).toMatch(
      /CREATE INDEX IF NOT EXISTS dispatch_dead_letters_open_idx\s+ON stac_higher\.dispatch_dead_letters \(collection_id, last_failed_at DESC\)\s+WHERE resolved_at IS NULL/,
    );
    expect(sql).toMatch(
      /CREATE INDEX IF NOT EXISTS dispatch_dead_letters_replay_idx\s+ON stac_higher\.dispatch_dead_letters \(replay_requested_at\)\s+WHERE replay_requested_at IS NOT NULL AND resolved_at IS NULL/,
    );
  });
});

describe("matchGatedRoute — /api/collections/[id]/dispatch-dead-letters (#252)", () => {
  const base = "/api/collections/sentinel-2/dispatch-dead-letters";

  it.each(["replay", "dismiss"] as const)(
    "gates POST .../%s and audits it against the collection",
    (action) => {
      expect(matchGatedRoute("POST", `${base}/${action}`)).toEqual({
        action,
        resourceType: "collection",
        resourceId: "sentinel-2",
      });
    },
  );

  it("leaves the list an open read (auth enforced in-route)", () => {
    expect(matchGatedRoute("GET", base)).toBeNull();
    expect(matchGatedRoute("POST", base)).toBeNull();
    expect(matchGatedRoute("POST", `${base}/other`)).toBeNull();
  });
});
