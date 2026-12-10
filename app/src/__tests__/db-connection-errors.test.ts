// @vitest-environment node
/**
 * #219: a connection the database drops must not crash the process. Node
 * throws an `error` event that has no listener, so these tests emit the
 * events pg-pool emits and assert nothing throws. No database is needed:
 * `new pg.Pool()` does not connect until the first query.
 */
import { EventEmitter } from "node:events";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createPool } from "@/lib/db/connection";

const DROPPED = "terminating connection due to administrator command";

describe("createPool connection errors", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("logs an error on an idle pooled connection instead of crashing", async () => {
    const log = vi.spyOn(console, "error").mockImplementation(() => {});
    const pool = createPool({ connectionString: "postgresql://u:p@db.invalid:5432/x" });

    expect(() => pool.emit("error", new Error(DROPPED), {})).not.toThrow();
    expect(log).toHaveBeenCalledTimes(1);
    expect(log).toHaveBeenCalledWith(`[db] connection error: ${DROPPED}`);
    // The URL (and its password) never reaches the log.
    expect(String(log.mock.calls[0][0])).not.toContain("u:p@");

    await pool.end();
  });

  it("logs an error on a checked-out connection instead of crashing", async () => {
    const log = vi.spyOn(console, "error").mockImplementation(() => {});
    const pool = createPool({ connectionString: "postgresql://u:p@db.invalid:5432/x" });
    // Stands in for a pg.Client: pg-pool emits `connect` once per new
    // connection and `acquire` at each checkout, when it also removes its own
    // error listener.
    const client = new EventEmitter();
    pool.emit("connect", client);
    pool.emit("acquire", client);

    expect(() => client.emit("error", new Error(DROPPED))).not.toThrow();
    expect(log).toHaveBeenCalledWith(`[db] connection error: ${DROPPED}`);

    await pool.end();
  });

  // #287: pg-pool keeps its own error listener on an idle connection and
  // forwards to the pool, so the connection's own listener fires too. Each
  // error must be logged once.
  it("logs an error on an idle connection once, not once per listener", async () => {
    const log = vi.spyOn(console, "error").mockImplementation(() => {});
    const pool = createPool({ connectionString: "postgresql://u:p@db.invalid:5432/x" });
    const client = new EventEmitter();
    pool.emit("connect", client);
    // What pg-pool's idle listener does: forward the client's error to the pool.
    client.on("error", (err) => pool.emit("error", err, client));

    client.emit("error", new Error(DROPPED));
    expect(log).toHaveBeenCalledTimes(1);
    expect(log).toHaveBeenCalledWith(`[db] connection error: ${DROPPED}`);

    await pool.end();
  });

  it("logs a checked-out connection's error once, and again once after it is released", async () => {
    const log = vi.spyOn(console, "error").mockImplementation(() => {});
    const pool = createPool({ connectionString: "postgresql://u:p@db.invalid:5432/x" });
    const client = new EventEmitter();
    const forward = (err: Error) => pool.emit("error", err, client);
    pool.emit("connect", client);

    // Checked out: pg-pool has removed its forwarding listener.
    pool.emit("acquire", client);
    client.emit("error", new Error(DROPPED));
    expect(log).toHaveBeenCalledTimes(1);

    // Released: pg-pool puts the forwarding listener back, then emits release.
    client.on("error", forward);
    pool.emit("release", undefined, client);
    client.emit("error", new Error(DROPPED));
    expect(log).toHaveBeenCalledTimes(2);

    await pool.end();
  });

  it("without the listener the same event would throw (guards the test itself)", () => {
    const bare = new EventEmitter();
    expect(() => bare.emit("error", new Error(DROPPED))).toThrow(DROPPED);
  });
});
