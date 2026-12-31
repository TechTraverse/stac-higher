// @vitest-environment node
import { describe, it, expect } from "vitest";
import {
  deliveryConfigSchema,
  ingestConfigSchema,
  parseAssociationCreate,
  parseAssociationUpdate,
} from "@/lib/associations/schemas";

const CONN_UUID = "3a9f1c2e-0000-4000-8000-000000000001";

describe("ingestConfigSchema", () => {
  it("fills §5.1 defaults from a minimal config", () => {
    const parsed = ingestConfigSchema.parse({ source_path: "/out" });
    expect(parsed.include).toEqual([]);
    expect(parsed.exclude).toEqual([]);
    expect(parsed.poll_frequency_seconds).toBe(300);
    expect(parsed.storage_mode).toBe("copy");
    expect(parsed.grouping).toEqual({
      rule: "none",
      timeout_seconds: 900,
      on_timeout: "ingest_partial",
    });
    expect(parsed.metadata.strategy).toBe("raster_auto");
    expect(parsed.metadata.defaults).toEqual({});
    expect(parsed.post_ingest).toBe("leave");
  });

  it("requires a source_path", () => {
    expect(ingestConfigSchema.safeParse({}).success).toBe(false);
  });

  it("refuses a partial-name source_path with a path_template and says what to write (#344)", () => {
    const r = ingestConfigSchema.safeParse({
      source_path: "hrrr.",
      path_template: "{Y}{m}{d}/conus/",
      window: { begin: "-1d" },
    });
    expect(r.success).toBe(false);
    const issue = !r.success && r.error.issues.find((i) => i.path[0] === "source_path");
    expect(issue && issue.message).toContain('write "hrrr./"');
  });

  it("accepts the bucket root and a trailing-slash directory with a path_template", () => {
    for (const source_path of ["/", "hrrr.2026/", "/out/"]) {
      expect(
        ingestConfigSchema.safeParse({
          source_path,
          path_template: "{Y}{m}{d}/conus/",
          window: { begin: "-1d" },
        }).success,
      ).toBe(true);
    }
  });

  it("enforces the 60s poll-frequency floor", () => {
    expect(
      ingestConfigSchema.safeParse({ source_path: "/o", poll_frequency_seconds: 30 })
        .success,
    ).toBe(false);
  });

  it("accepts leave/delete/move: post-ingest, rejects others", () => {
    for (const v of ["leave", "delete", "move:/archive"]) {
      expect(
        ingestConfigSchema.safeParse({ source_path: "/o", post_ingest: v }).success,
      ).toBe(true);
    }
    expect(
      ingestConfigSchema.safeParse({ source_path: "/o", post_ingest: "move" })
        .success,
    ).toBe(false);
  });

  it("rejects unknown keys (strict contract with the pipeline)", () => {
    expect(
      ingestConfigSchema.safeParse({ source_path: "/o", bogus: true }).success,
    ).toBe(false);
  });

  it("rejects reference mode with post_ingest delete", () => {
    const result = ingestConfigSchema.safeParse({
      source_path: "/out",
      storage_mode: "reference",
      post_ingest: "delete",
    });
    expect(result.success).toBe(false);
    if (!result.success) {
      expect(result.error.issues[0].path).toEqual(["post_ingest"]);
    }
  });

  it("rejects reference mode with post_ingest move", () => {
    const result = ingestConfigSchema.safeParse({
      source_path: "/out",
      storage_mode: "reference",
      post_ingest: "move:/archive",
    });
    expect(result.success).toBe(false);
  });

  it("allows reference mode with post_ingest leave", () => {
    const result = ingestConfigSchema.safeParse({
      source_path: "/out",
      storage_mode: "reference",
      post_ingest: "leave",
    });
    expect(result.success).toBe(true);
  });

  it("still allows copy mode with post_ingest delete", () => {
    const result = ingestConfigSchema.safeParse({
      source_path: "/out",
      storage_mode: "copy",
      post_ingest: "delete",
    });
    expect(result.success).toBe(true);
  });
});

describe("parseAssociationCreate", () => {
  it("accepts a valid ingest association and defaults expectation to null", () => {
    const parsed = parseAssociationCreate({
      connection_id: CONN_UUID,
      direction: "ingest",
      config: { source_path: "/out" },
    });
    expect(parsed.success).toBe(true);
    if (parsed.success) {
      expect(parsed.data.enabled).toBe(true);
      expect(parsed.data.expectation).toBeNull();
    }
  });

  it("accepts a valid delivery association create payload", () => {
    const parsed = parseAssociationCreate({
      connection_id: CONN_UUID,
      direction: "deliver",
      config: { path_template: "{collection}/{item_id}/{filename}" },
    });
    expect(parsed.success).toBe(true);
    if (parsed.success) {
      expect(parsed.data.direction).toBe("deliver");
      expect(parsed.data.enabled).toBe(true);
      expect(parsed.data.expectation).toBeNull();
    }
  });

  it("rejects a non-uuid connection_id", () => {
    const parsed = parseAssociationCreate({
      connection_id: "not-a-uuid",
      direction: "ingest",
      config: { source_path: "/out" },
    });
    expect(parsed.success).toBe(false);
  });

  it("accepts a declared expectation, per direction (M2-A §5.1)", () => {
    const ingest = parseAssociationCreate({
      connection_id: CONN_UUID,
      direction: "ingest",
      config: { source_path: "/out" },
      expectation: { expect_activity_within_seconds: 3600 },
    });
    expect(ingest.success).toBe(true);
    if (ingest.success) {
      expect(ingest.data.expectation).toEqual({
        expect_activity_within_seconds: 3600,
      });
    }
    const deliver = parseAssociationCreate({
      connection_id: CONN_UUID,
      direction: "deliver",
      config: { path_template: "{filename}" },
      expectation: { deliver_within_seconds: 30 },
    });
    expect(deliver.success).toBe(true);
  });

  it("rejects the other direction's expectation key", () => {
    expect(
      parseAssociationCreate({
        connection_id: CONN_UUID,
        direction: "ingest",
        config: { source_path: "/out" },
        expectation: { deliver_within_seconds: 30 },
      }).success,
    ).toBe(false);
    expect(
      parseAssociationCreate({
        connection_id: CONN_UUID,
        direction: "deliver",
        config: { path_template: "{filename}" },
        expectation: { expect_activity_within_seconds: 3600 },
      }).success,
    ).toBe(false);
  });
});

describe("parseAssociationUpdate", () => {
  it("accepts a partial patch (enabled only) for both directions", () => {
    expect(parseAssociationUpdate({ enabled: false }, "ingest").success).toBe(
      true,
    );
    expect(parseAssociationUpdate({ enabled: false }, "deliver").success).toBe(
      true,
    );
  });

  it("re-validates config when present", () => {
    expect(parseAssociationUpdate({ config: {} }, "ingest").success).toBe(false);
    expect(
      parseAssociationUpdate({ config: { source_path: "/o" } }, "ingest")
        .success,
    ).toBe(true);
  });

  it("validates config against the row's direction (I-39)", () => {
    const ingestConfig = { source_path: "/o" };
    const deliveryConfig = { path_template: "{filename}" };
    // An ingest-shaped config on a deliver row used to pass validation and
    // stall the dispatcher — it must be rejected now, and vice versa.
    expect(
      parseAssociationUpdate({ config: ingestConfig }, "deliver").success,
    ).toBe(false);
    expect(
      parseAssociationUpdate({ config: deliveryConfig }, "ingest").success,
    ).toBe(false);
    expect(
      parseAssociationUpdate({ config: deliveryConfig }, "deliver").success,
    ).toBe(true);
  });

  it("allows clearing the expectation with null", () => {
    const parsed = parseAssociationUpdate({ expectation: null }, "ingest");
    expect(parsed.success).toBe(true);
  });

  it("validates the expectation against the row's direction", () => {
    expect(
      parseAssociationUpdate(
        { expectation: { deliver_within_seconds: 30 } },
        "deliver",
      ).success,
    ).toBe(true);
    expect(
      parseAssociationUpdate(
        { expectation: { deliver_within_seconds: 30 } },
        "ingest",
      ).success,
    ).toBe(false);
    expect(
      parseAssociationUpdate(
        { expectation: { expect_activity_within_seconds: 0 } },
        "ingest",
      ).success,
    ).toBe(false);
  });
});

describe("deliveryConfigSchema (§5.1)", () => {
  it("applies defaults for a minimal delivery config", () => {
    const parsed = deliveryConfigSchema.parse({
      path_template: "{collection}/{item_id}/{filename}",
    });
    expect(parsed.item_filter).toBeNull();
    expect(parsed.asset_keys).toBeNull();
    expect(parsed.payload).toEqual({
      item_json: false,
      checksums: null,
      completion_marker: false,
    });
    expect(parsed.on_update).toBe("redeliver");
    expect(parsed.overwrite).toBe("if_newer");
    expect(parsed.retry).toEqual({ max_attempts: 5, backoff: "exponential" });
    expect(parsed.max_concurrent_transfers).toBe(4);
  });

  it("requires a non-empty path_template", () => {
    expect(() => deliveryConfigSchema.parse({ path_template: "" })).toThrow();
  });

  it("accepts a delivery association create payload", () => {
    const result = parseAssociationCreate({
      connection_id: "11111111-1111-4111-8111-111111111111",
      direction: "deliver",
      config: { path_template: "{collection}/{item_id}/{filename}" },
    });
    expect(result.success).toBe(true);
  });
});

describe("metadata.strategy extractor (G-6)", () => {
  const PROC = "5c9f1c2e-0000-4000-8000-0000000000e1";
  it("accepts an extractor with a process id", () => {
    const r = ingestConfigSchema.safeParse({
      source_path: "/out",
      metadata: { strategy: "extractor", extractor: { process_id: PROC } },
    });
    expect(r.success).toBe(true);
    expect(r.success && r.data.metadata.extractor?.process_id).toBe(PROC);
  });
  it("refuses extractor without a process id", () => {
    const r = ingestConfigSchema.safeParse({
      source_path: "/out",
      metadata: { strategy: "extractor" },
    });
    expect(r.success).toBe(false);
  });
  it("refuses a non-uuid process id", () => {
    const r = ingestConfigSchema.safeParse({
      source_path: "/out",
      metadata: { strategy: "extractor", extractor: { process_id: "goes" } },
    });
    expect(r.success).toBe(false);
  });
  it("refuses an extractor block on another strategy", () => {
    const r = ingestConfigSchema.safeParse({
      source_path: "/out",
      metadata: { strategy: "defaults_only", extractor: { process_id: PROC } },
    });
    expect(r.success).toBe(false);
  });
});
