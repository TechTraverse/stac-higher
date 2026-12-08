// @vitest-environment node
/**
 * #219: `runMigrations()` attaches the outbox trigger to pgstac.items on every
 * call. It used to DROP and re-CREATE it (ACCESS EXCLUSIVE on the items table
 * at every pod start); it now creates it only when missing, with a bounded
 * lock wait, under a savepoint so a lock timeout is not fatal.
 *
 * The DB layer is mocked, as in migrate-ordering.test.ts: what is under test
 * is the SQL text and the runner's handling of it, not Postgres.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const db = vi.hoisted(() => ({
  executed: [] as string[],
  /** Thrown when the trigger reconcile runs; null = succeeds. */
  reconcileError: null as unknown,
}));

vi.mock("@/lib/db/connection", () => ({
  query: vi.fn(async () => ({ rows: [] })),
  getClient: vi.fn(async () => ({
    query: vi.fn(async (sql: string) => {
      db.executed.push(sql);
      if (sql.includes("item_events_capture_trg") && db.reconcileError) {
        throw db.reconcileError;
      }
      return { rows: [] };
    }),
    release: vi.fn(),
  })),
}));

type MigrateModule = typeof import("@/lib/db/migrate");

/** A fresh module: the `migrated` latch is module state. The mocked client
 * reports no recorded migrations, so every entry "applies" (nothing runs), and
 * then the two per-call reconciles run. */
async function freshModule(): Promise<MigrateModule> {
  vi.resetModules();
  return import("@/lib/db/migrate");
}

function lockTimeout(): Error {
  return Object.assign(new Error("canceling statement due to lock timeout"), {
    code: "55P03",
  });
}

beforeEach(() => {
  db.executed = [];
  db.reconcileError = null;
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("RECONCILE_OUTBOX_TRIGGER_SQL", () => {
  let sql: string;
  beforeEach(async () => {
    sql = (await freshModule()).RECONCILE_OUTBOX_TRIGGER_SQL;
  });

  it("never drops the trigger", () => {
    expect(sql).not.toMatch(/DROP\s+TRIGGER/i);
  });

  it("creates it only when pg_trigger has no such trigger on pgstac.items", () => {
    const guard = sql.indexOf("NOT EXISTS");
    expect(guard).toBeGreaterThan(-1);
    expect(sql.slice(guard)).toMatch(
      /FROM pg_trigger\s+WHERE tgrelid = to_regclass\('pgstac\.items'\)\s+AND tgname = 'item_events_capture_trg'/,
    );
    expect(guard).toBeLessThan(sql.indexOf("CREATE TRIGGER"));
  });

  it("does not cast to regclass, which fails at plan time where pgstac is absent", () => {
    expect(sql).not.toContain("::regclass");
  });

  it("bounds the lock wait around CREATE TRIGGER and restores the prior lock_timeout", () => {
    const set = sql.indexOf("set_config('lock_timeout', '10s', true)");
    const create = sql.indexOf("CREATE TRIGGER");
    const restore = sql.indexOf("set_config('lock_timeout', prior_lock_timeout, true)");
    expect(sql.indexOf("prior_lock_timeout := current_setting('lock_timeout')")).toBeLessThan(set);
    expect(set).toBeGreaterThan(-1);
    expect(set).toBeLessThan(create);
    expect(restore).toBeGreaterThan(create);
  });
});

describe("runMigrations and the outbox trigger", () => {
  it("runs the reconcile inside a savepoint, then commits", async () => {
    const { runMigrations, RECONCILE_OUTBOX_TRIGGER_SQL } = await freshModule();
    await runMigrations();

    const at = db.executed.indexOf(RECONCILE_OUTBOX_TRIGGER_SQL);
    expect(db.executed[at - 1]).toBe("SAVEPOINT reconcile_outbox_trigger");
    expect(db.executed[at + 1]).toBe("RELEASE SAVEPOINT reconcile_outbox_trigger");
    expect(db.executed.at(-1)).toBe("COMMIT");
  });

  it("latches once the trigger is in place: the next call touches nothing", async () => {
    const { runMigrations } = await freshModule();
    await runMigrations();
    db.executed = [];
    await runMigrations();
    expect(db.executed).toEqual([]);
  });

  it("a lock timeout rolls back to the savepoint, warns, and still commits", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const { runMigrations } = await freshModule();
    db.reconcileError = lockTimeout();

    await expect(runMigrations()).resolves.toBeUndefined();

    const rollbackTo = db.executed.indexOf("ROLLBACK TO SAVEPOINT reconcile_outbox_trigger");
    expect(rollbackTo).toBeGreaterThan(-1);
    expect(db.executed).not.toContain("RELEASE SAVEPOINT reconcile_outbox_trigger");
    // The partition reconcile still runs after it, and the run commits.
    // (findLastIndex: migration 018's own SQL also creates partitions.)
    const partitions = db.executed.findLastIndex((s) => s.includes("PARTITION OF stac_higher"));
    expect(partitions).toBeGreaterThan(rollbackTo);
    expect(db.executed.at(-1)).toBe("COMMIT");
    expect(db.executed).not.toContain("ROLLBACK");
    expect(warn).toHaveBeenCalledWith(expect.stringContaining("item_events_capture_trg"));
  });

  it("after a lock timeout, waits OUTBOX_TRIGGER_RETRY_MS, then tries again", async () => {
    vi.spyOn(console, "warn").mockImplementation(() => {});
    vi.useFakeTimers({ toFake: ["Date"] });
    const { runMigrations, OUTBOX_TRIGGER_RETRY_MS, RECONCILE_OUTBOX_TRIGGER_SQL } =
      await freshModule();
    db.reconcileError = lockTimeout();
    await runMigrations();

    // Within the window: returns at once, no database work.
    db.executed = [];
    vi.advanceTimersByTime(OUTBOX_TRIGGER_RETRY_MS - 1);
    await runMigrations();
    expect(db.executed).toEqual([]);

    // After it: runs again, and this time the trigger gets created.
    db.reconcileError = null;
    vi.advanceTimersByTime(1);
    await runMigrations();
    expect(db.executed).toContain(RECONCILE_OUTBOX_TRIGGER_SQL);
    expect(db.executed).toContain("RELEASE SAVEPOINT reconcile_outbox_trigger");

    // Now latched for good.
    db.executed = [];
    vi.advanceTimersByTime(OUTBOX_TRIGGER_RETRY_MS * 10);
    await runMigrations();
    expect(db.executed).toEqual([]);
  });

  it("any other error still fails the whole run", async () => {
    const { runMigrations } = await freshModule();
    db.reconcileError = Object.assign(new Error("permission denied for table items"), {
      code: "42501",
    });

    await expect(runMigrations()).rejects.toThrow("permission denied");
    expect(db.executed).toContain("ROLLBACK");
    expect(db.executed).not.toContain("COMMIT");
    expect(db.executed).not.toContain("ROLLBACK TO SAVEPOINT reconcile_outbox_trigger");
  });
});

describe("runMigrations concurrency (#219)", () => {
  it("callers that arrive during a run share it instead of starting their own", async () => {
    const { runMigrations } = await freshModule();

    await Promise.all([runMigrations(), runMigrations(), runMigrations()]);

    // One transaction, one advisory-lock wait.
    expect(db.executed.filter((sql) => sql === "BEGIN")).toHaveLength(1);
    expect(
      db.executed.filter((sql) => sql.startsWith("SELECT pg_advisory_xact_lock")),
    ).toHaveLength(1);
  });

  it("a failed run is not cached: the next call tries again", async () => {
    const { runMigrations } = await freshModule();
    db.reconcileError = Object.assign(new Error("permission denied"), { code: "42501" });
    await expect(runMigrations()).rejects.toThrow("permission denied");

    db.reconcileError = null;
    db.executed = [];
    await runMigrations();
    expect(db.executed.at(-1)).toBe("COMMIT");
  });
});
