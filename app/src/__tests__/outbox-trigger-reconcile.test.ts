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
  /** What pg_try_advisory_xact_lock answers (#287: retries only). */
  tryLockAcquired: true,
  /** Thrown by getClient(); null = hands out a client. */
  getClientError: null as unknown,
  /** Thrown by a plain ROLLBACK; null = succeeds. */
  rollbackError: null as unknown,
  /** What each client's release() was called with, in order. */
  releases: [] as unknown[][],
}));

vi.mock("@/lib/db/connection", () => ({
  query: vi.fn(async () => ({ rows: [] })),
  getClient: vi.fn(async () => {
    if (db.getClientError) throw db.getClientError;
    return {
    query: vi.fn(async (sql: string) => {
      db.executed.push(sql);
      if (sql === "ROLLBACK" && db.rollbackError) throw db.rollbackError;
      if (sql.includes("item_events_capture_trg") && db.reconcileError) {
        throw db.reconcileError;
      }
      if (sql.includes("pg_try_advisory_xact_lock")) {
        return { rows: [{ locked: db.tryLockAcquired }] };
      }
      return { rows: [] };
    }),
    release: vi.fn((...args: unknown[]) => {
      db.releases.push(args);
    }),
    };
  }),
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
  db.tryLockAcquired = true;
  db.getClientError = null;
  db.rollbackError = null;
  db.releases = [];
  // No jitter unless a test asks for it: a factor of exactly 1.
  vi.spyOn(Math, "random").mockReturnValue(0.5);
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

  it("backs off: each further lock timeout doubles the wait, up to the cap (#287)", async () => {
    vi.spyOn(console, "warn").mockImplementation(() => {});
    vi.useFakeTimers({ toFake: ["Date"] });
    const { runMigrations, OUTBOX_TRIGGER_RETRY_MS, RECONCILE_OUTBOX_TRIGGER_SQL } =
      await freshModule();
    db.reconcileError = lockTimeout();
    await runMigrations(); // attempt 1 fails: wait 60 s
    vi.advanceTimersByTime(OUTBOX_TRIGGER_RETRY_MS);
    await runMigrations(); // attempt 2 fails: wait 120 s

    db.executed = [];
    vi.advanceTimersByTime(2 * OUTBOX_TRIGGER_RETRY_MS - 1);
    await runMigrations();
    expect(db.executed).toEqual([]);

    vi.advanceTimersByTime(1);
    await runMigrations();
    expect(db.executed).toContain(RECONCILE_OUTBOX_TRIGGER_SQL);
  });

  it("a retry takes the advisory lock only if it is free, and skips when another pod holds it (#287)", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    vi.useFakeTimers({ toFake: ["Date"] });
    const { runMigrations, OUTBOX_TRIGGER_RETRY_MS, RECONCILE_OUTBOX_TRIGGER_SQL } =
      await freshModule();
    db.reconcileError = lockTimeout();
    await runMigrations();
    // The first run waits for the lock: its migrations must apply before any request.
    expect(db.executed.some((s) => s.startsWith("SELECT pg_advisory_xact_lock"))).toBe(true);
    expect(warn).toHaveBeenCalledTimes(1);

    // Retry while another pod holds the lock: no reconcile, no warning, no
    // migrations re-read; the transaction ends and a later retry is scheduled.
    db.executed = [];
    db.tryLockAcquired = false;
    vi.advanceTimersByTime(OUTBOX_TRIGGER_RETRY_MS);
    await runMigrations();
    expect(db.executed.some((s) => s.startsWith("SELECT pg_try_advisory_xact_lock"))).toBe(true);
    expect(db.executed.some((s) => s.startsWith("SELECT pg_advisory_xact_lock"))).toBe(false);
    expect(db.executed).not.toContain(RECONCILE_OUTBOX_TRIGGER_SQL);
    expect(db.executed).not.toContain("SELECT name FROM stac_higher.migrations");
    expect(db.executed.at(-1)).toBe("ROLLBACK");
    expect(warn).toHaveBeenCalledTimes(1);

    db.executed = [];
    await runMigrations();
    expect(db.executed).toEqual([]);

    // A skip touched nothing on the items table, so it does not grow the
    // backoff: the next retry comes after the same wait as before.
    db.executed = [];
    vi.advanceTimersByTime(OUTBOX_TRIGGER_RETRY_MS);
    await runMigrations();
    expect(db.executed.some((s) => s.startsWith("SELECT pg_try_advisory_xact_lock"))).toBe(true);

    // Lock free on the next retry (the other pod created the trigger, or not):
    // runs the reconcile and latches once it succeeds.
    db.tryLockAcquired = true;
    db.reconcileError = null;
    vi.advanceTimersByTime(4 * OUTBOX_TRIGGER_RETRY_MS);
    await runMigrations();
    expect(db.executed).toContain(RECONCILE_OUTBOX_TRIGGER_SQL);
    expect(db.executed.at(-1)).toBe("COMMIT");
    db.executed = [];
    vi.advanceTimersByTime(60 * OUTBOX_TRIGGER_RETRY_MS);
    await runMigrations();
    expect(db.executed).toEqual([]);
  });

  it("a retry that fails for another reason does not fail the caller, and backs off (#287)", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    vi.useFakeTimers({ toFake: ["Date"] });
    const { runMigrations, OUTBOX_TRIGGER_RETRY_MS, RECONCILE_OUTBOX_TRIGGER_SQL } =
      await freshModule();
    db.reconcileError = lockTimeout();
    await runMigrations(); // migrations committed; trigger skipped: attempt 1

    // The retry hits a non-lock error. This process's migrations are already
    // applied, so the request that happened to trigger the retry still succeeds.
    db.reconcileError = Object.assign(new Error("connection terminated unexpectedly"), {
      code: "57P01",
    });
    vi.advanceTimersByTime(OUTBOX_TRIGGER_RETRY_MS);
    await expect(runMigrations()).resolves.toBeUndefined();
    expect(db.executed).toContain("ROLLBACK");
    expect(warn).toHaveBeenLastCalledWith(
      expect.stringContaining("connection terminated unexpectedly"),
    );

    // It counts as a failed attempt: the next retry waits the doubled backoff.
    db.reconcileError = null;
    db.executed = [];
    vi.advanceTimersByTime(2 * OUTBOX_TRIGGER_RETRY_MS - 1);
    await runMigrations();
    expect(db.executed).toEqual([]);
    vi.advanceTimersByTime(1);
    await runMigrations();
    expect(db.executed).toContain(RECONCILE_OUTBOX_TRIGGER_SQL);
    expect(db.executed.at(-1)).toBe("COMMIT");
  });

  it("a retry that cannot even get a connection does not fail the caller, and backs off (#287)", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    vi.useFakeTimers({ toFake: ["Date"] });
    const { runMigrations, OUTBOX_TRIGGER_RETRY_MS, RECONCILE_OUTBOX_TRIGGER_SQL } =
      await freshModule();
    db.reconcileError = lockTimeout();
    await runMigrations();

    // The pool is saturated (bulk load): getClient() times out.
    db.getClientError = new Error("timeout exceeded when trying to connect");
    vi.advanceTimersByTime(OUTBOX_TRIGGER_RETRY_MS);
    await expect(runMigrations()).resolves.toBeUndefined();
    expect(warn).toHaveBeenLastCalledWith(
      expect.stringContaining("timeout exceeded when trying to connect"),
    );

    // Backed off (doubled), not retried by the very next request.
    db.getClientError = null;
    db.reconcileError = null;
    db.executed = [];
    vi.advanceTimersByTime(2 * OUTBOX_TRIGGER_RETRY_MS - 1);
    await runMigrations();
    expect(db.executed).toEqual([]);
    vi.advanceTimersByTime(1);
    await runMigrations();
    expect(db.executed).toContain(RECONCILE_OUTBOX_TRIGGER_SQL);
  });

  it("a first run that cannot get a connection still fails its caller", async () => {
    const { runMigrations } = await freshModule();
    db.getClientError = new Error("timeout exceeded when trying to connect");
    await expect(runMigrations()).rejects.toThrow("timeout exceeded");
  });

  it("releases the client as broken when ROLLBACK itself fails", async () => {
    const { runMigrations } = await freshModule();
    db.reconcileError = Object.assign(new Error("permission denied"), { code: "42501" });
    const rollbackFailure = new Error("rollback failed");
    db.rollbackError = rollbackFailure;
    await expect(runMigrations()).rejects.toThrow("permission denied");
    expect(db.releases).toEqual([[rollbackFailure]]);
  });

  it("releases the client normally after a clean run", async () => {
    const { runMigrations } = await freshModule();
    await runMigrations();
    expect(db.releases).toEqual([[undefined]]);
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

describe("outboxTriggerRetryDelay (#287)", () => {
  let mod: MigrateModule;
  beforeEach(async () => {
    mod = await freshModule();
  });

  it("starts at OUTBOX_TRIGGER_RETRY_MS and doubles per failed attempt", () => {
    const { outboxTriggerRetryDelay, OUTBOX_TRIGGER_RETRY_MS } = mod;
    const mid = () => 0.5;
    expect(outboxTriggerRetryDelay(1, mid)).toBe(OUTBOX_TRIGGER_RETRY_MS);
    expect(outboxTriggerRetryDelay(2, mid)).toBe(2 * OUTBOX_TRIGGER_RETRY_MS);
    expect(outboxTriggerRetryDelay(3, mid)).toBe(4 * OUTBOX_TRIGGER_RETRY_MS);
  });

  it("jitters by up to 25 % either way, so pods that failed together spread out", () => {
    const { outboxTriggerRetryDelay, OUTBOX_TRIGGER_RETRY_MS } = mod;
    expect(outboxTriggerRetryDelay(1, () => 0)).toBe(0.75 * OUTBOX_TRIGGER_RETRY_MS);
    expect(outboxTriggerRetryDelay(1, () => 0.999999)).toBeCloseTo(
      1.25 * OUTBOX_TRIGGER_RETRY_MS,
      -1,
    );
  });

  it("never exceeds OUTBOX_TRIGGER_RETRY_MAX_MS, however many attempts failed", () => {
    const { outboxTriggerRetryDelay, OUTBOX_TRIGGER_RETRY_MAX_MS } = mod;
    for (const attempt of [5, 10, 50, 2000]) {
      expect(outboxTriggerRetryDelay(attempt, () => 0.999999)).toBe(OUTBOX_TRIGGER_RETRY_MAX_MS);
    }
    expect(outboxTriggerRetryDelay(2000, () => 0)).toBe(0.75 * OUTBOX_TRIGGER_RETRY_MAX_MS);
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
