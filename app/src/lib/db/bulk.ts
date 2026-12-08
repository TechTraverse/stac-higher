// Bounds for the reference-removal work behind connection and association
// delete (#219). Those paths scan and update every ingest_files row of the
// connection or association, which on a large one can outrun the pool's
// 30 s DATABASE_STATEMENT_TIMEOUT_MS. Both helpers raise the limit for their
// own transaction only (SET LOCAL reverts at COMMIT/ROLLBACK), and keep it
// finite: the write holds row locks the pipeline's ingest jobs wait on with
// no timeout of their own, so an unbounded run could keep their worker slots
// indefinitely. The 10 min bound is unmeasured: #283 measures it and decides
// whether to batch the UPDATE or move it to the pipeline.
import type pg from "pg";
import { getClient } from "@/lib/db/connection";

export const BULK_STATEMENT_TIMEOUT = "10min";
/** The write waits this long for a row lock (a pipeline ingest transaction
 * on the same rows) before failing with LOCK_NOT_AVAILABLE. */
export const BULK_LOCK_TIMEOUT = "10s";

/** Postgres `lock_not_available`: raised when lock_timeout expires. */
export const LOCK_NOT_AVAILABLE = "55P03";

/** True when `err` is the write giving up on a row lock: the rows are busy,
 * and the same request can be retried. */
export function isLockTimeout(err: unknown): boolean {
  return (
    typeof err === "object" &&
    err !== null &&
    (err as { code?: unknown }).code === LOCK_NOT_AVAILABLE
  );
}

/** The 409 body a delete route answers a lock timeout with. The soft
 * delete was rolled back, so the record is still live; reference items
 * removed before it stay removed, and a retry finishes the rest. */
export function lockBusyBody(what: string): { error: string; retryable: true } {
  return {
    error: `The ${what} is busy with an ingest in progress and was not deleted. Try again in a minute.`,
    retryable: true,
  };
}

async function inTransaction<T>(
  begin: string,
  settings: string[],
  fn: (client: pg.PoolClient) => Promise<T>,
): Promise<T> {
  const client = await getClient();
  try {
    await client.query(begin);
    for (const setting of settings) await client.query(setting);
    const result = await fn(client);
    await client.query("COMMIT");
    return result;
  } catch (err) {
    await client.query("ROLLBACK").catch(() => {});
    throw err;
  } finally {
    client.release();
  }
}

/** One read-only statement under the bulk statement limit. */
export async function bulkRead<T extends pg.QueryResultRow>(
  text: string,
  params: unknown[],
): Promise<pg.QueryResult<T>> {
  return inTransaction(
    "BEGIN READ ONLY",
    [`SET LOCAL statement_timeout = '${BULK_STATEMENT_TIMEOUT}'`],
    (client) => client.query<T>(text, params),
  );
}

/** A write transaction under the bulk statement limit and the lock-wait
 * limit. A lock wait past the limit rejects with LOCK_NOT_AVAILABLE
 * (`isLockTimeout`); the transaction is rolled back. */
export async function withBulkWrite<T>(
  fn: (client: pg.PoolClient) => Promise<T>,
): Promise<T> {
  return inTransaction(
    "BEGIN",
    [
      `SET LOCAL statement_timeout = '${BULK_STATEMENT_TIMEOUT}'`,
      `SET LOCAL lock_timeout = '${BULK_LOCK_TIMEOUT}'`,
    ],
    fn,
  );
}
