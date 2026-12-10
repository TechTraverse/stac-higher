// @vitest-environment node
/**
 * #218: monthly partitions of item_events and audit_log must keep being
 * created for the life of the process, not only at its first start-up. The
 * once-only MIGRATIONS stay once-only; the partition reconcile re-runs on a
 * time gate (calendar month changed, or PARTITION_RECONCILE_INTERVAL_MS
 * passed) checked on the runMigrations() call path.
 *
 * The DB layer is mocked (as in outbox-trigger-reconcile.test.ts): the
 * assertions are on the SQL issued and the runner's handling of it.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const db = vi.hoisted(() => ({
  executed: [] as string[],
  /** Thrown by the partition reconcile SQL; null = succeeds. */
  partitionError: null as unknown,
  /** What pg_try_advisory_xact_lock answers. */
  tryLockAcquired: true,
  /** Resolves a held partition reconcile (concurrency test); null = immediate. */
  gate: null as Promise<void> | null,
}));

vi.mock("@/lib/db/connection", () => ({
  query: vi.fn(async () => ({ rows: [] })),
  getClient: vi.fn(async () => ({
    query: vi.fn(async (sql: string) => {
      db.executed.push(sql);
      if (sql.includes("FOREACH tbl IN ARRAY")) {
        if (db.gate) await db.gate;
        if (db.partitionError) throw db.partitionError;
      }
      if (sql.includes("pg_try_advisory_xact_lock")) {
        return { rows: [{ locked: db.tryLockAcquired }] };
      }
      return { rows: [] };
    }),
    release: vi.fn(),
  })),
}));

type MigrateModule = typeof import("@/lib/db/migrate");

async function freshModule(): Promise<MigrateModule> {
  vi.resetModules();
  return import("@/lib/db/migrate");
}

/** The partition reconcile statements issued (the DO block that creates
 * partitions; migration 018's own SQL is not a DO block of this shape). */
function reconciles(mod: MigrateModule): string[] {
  return db.executed.filter((s) => s === mod.RECONCILE_PARTITIONS_SQL);
}

const HOUR = 3_600_000;

beforeEach(() => {
  db.executed = [];
  db.partitionError = null;
  db.tryLockAcquired = true;
  db.gate = null;
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-12-09T10:00:00Z"));
  vi.spyOn(console, "warn").mockImplementation(() => {});
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("RECONCILE_PARTITIONS_SQL", () => {
  it("pre-creates PARTITION_MONTHS_AHEAD (3) months, and only creates what is missing", async () => {
    const mod = await freshModule();
    expect(mod.PARTITION_MONTHS_AHEAD).toBe(3);
    expect(mod.RECONCILE_PARTITIONS_SQL).toContain("FOR m IN 1..3 LOOP");
    // Existence is read from the catalog first: the usual case takes no lock.
    expect(mod.RECONCILE_PARTITIONS_SQL).toContain("to_regclass");
    expect(mod.RECONCILE_PARTITIONS_SQL).not.toMatch(/DEFAULT/i);
  });
});

describe("runMigrations keeps partitions provisioned", () => {
  it("the first run reconciles partitions and applies migrations", async () => {
    const mod = await freshModule();
    await mod.runMigrations();
    expect(reconciles(mod)).toHaveLength(1);
    expect(db.executed).toContain("SELECT name FROM stac_higher.migrations");
  });

  it("calls inside the gate touch nothing", async () => {
    const mod = await freshModule();
    await mod.runMigrations();
    db.executed = [];
    vi.advanceTimersByTime(mod.PARTITION_RECONCILE_INTERVAL_MS - 1);
    await mod.runMigrations();
    expect(db.executed).toEqual([]);
  });

  it("after the interval, runs only the partition reconcile: no migrations, no trigger SQL", async () => {
    const mod = await freshModule();
    await mod.runMigrations();
    db.executed = [];
    vi.advanceTimersByTime(mod.PARTITION_RECONCILE_INTERVAL_MS);
    await mod.runMigrations();

    expect(reconciles(mod)).toHaveLength(1);
    expect(db.executed).not.toContain("SELECT name FROM stac_higher.migrations");
    expect(db.executed).not.toContain(mod.RECONCILE_OUTBOX_TRIGGER_SQL);
    expect(db.executed[0]).toBe("BEGIN");
    expect(db.executed.some((s) => s.includes("lock_timeout"))).toBe(true);
    expect(db.executed.at(-1)).toBe("COMMIT");
  });

  it("a process idle past the last pre-created month reconciles on its next call (frozen clock)", async () => {
    const mod = await freshModule();
    await mod.runMigrations(); // 2026-12-09: partitions through 2027-03
    db.executed = [];

    vi.setSystemTime(new Date("2027-04-02T00:00:00Z")); // past the last one
    await mod.runMigrations();
    expect(reconciles(mod)).toHaveLength(1);
    expect(db.executed).not.toContain("SELECT name FROM stac_higher.migrations");
  });

  it("a month boundary makes it due even inside the interval", async () => {
    const mod = await freshModule();
    vi.setSystemTime(new Date("2026-12-31T23:59:00Z"));
    await mod.runMigrations();
    db.executed = [];
    vi.setSystemTime(new Date("2027-01-01T00:01:00Z")); // 2 minutes later
    await mod.runMigrations();
    expect(reconciles(mod)).toHaveLength(1);
  });

  it("concurrent due calls share one reconcile", async () => {
    const mod = await freshModule();
    await mod.runMigrations();
    db.executed = [];
    vi.advanceTimersByTime(mod.PARTITION_RECONCILE_INTERVAL_MS);
    let release!: () => void;
    db.gate = new Promise<void>((r) => (release = r));

    const calls = Promise.all([mod.runMigrations(), mod.runMigrations(), mod.runMigrations()]);
    await vi.waitFor(() => expect(reconciles(mod)).toHaveLength(1));
    release();
    await calls;
    expect(reconciles(mod)).toHaveLength(1);
    expect(db.executed.filter((s) => s === "BEGIN")).toHaveLength(1);
  });

  it("a failed reconcile does not fail the caller, rolls back, and is retried after the backoff, not 12 h", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const mod = await freshModule();
    await mod.runMigrations();
    vi.advanceTimersByTime(mod.PARTITION_RECONCILE_INTERVAL_MS);
    db.executed = [];
    db.partitionError = Object.assign(new Error("permission denied"), { code: "42501" });

    await expect(mod.runMigrations()).resolves.toBeUndefined();
    expect(db.executed).toContain("ROLLBACK");
    expect(db.executed).not.toContain("COMMIT");
    expect(warn).toHaveBeenCalledWith(expect.stringContaining("permission denied"));

    // Inside the backoff: nothing.
    db.executed = [];
    vi.advanceTimersByTime(mod.PARTITION_RECONCILE_RETRY_MS - 1);
    await mod.runMigrations();
    expect(db.executed).toEqual([]);

    // After it: tried again, and this time it lands and the gate resets.
    db.partitionError = null;
    vi.advanceTimersByTime(1);
    await mod.runMigrations();
    expect(reconciles(mod)).toHaveLength(1);
    expect(db.executed.at(-1)).toBe("COMMIT");
    db.executed = [];
    await mod.runMigrations();
    expect(db.executed).toEqual([]);
  });

  it("steps aside when another pod holds the advisory lock, and retries after the backoff", async () => {
    const mod = await freshModule();
    await mod.runMigrations();
    vi.advanceTimersByTime(mod.PARTITION_RECONCILE_INTERVAL_MS);
    db.executed = [];
    db.tryLockAcquired = false;

    await mod.runMigrations();
    expect(reconciles(mod)).toHaveLength(0);
    expect(db.executed.at(-1)).toBe("ROLLBACK");

    db.tryLockAcquired = true;
    vi.advanceTimersByTime(mod.PARTITION_RECONCILE_RETRY_MS);
    await mod.runMigrations();
    expect(reconciles(mod)).toHaveLength(1);
  });
});
