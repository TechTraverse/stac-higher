// Postgres connection pool, built lazily from the environment.
//
// TLS (RDS): when PGSSLROOTCERT names a CA bundle, the pool verifies the server
// certificate against it. Node's TLS also checks the hostname (`servername` is
// the host), so this is libpq's `verify-full`. PGSSLROOTCERT is the libpq
// variable name, so the pipeline and the app share one setting (libpq clients also need
// `PGSSLMODE=verify-full`; node-postgres verifies whenever the bundle is set). An unreadable
// or empty bundle throws, naming the path; there is never a silent fallback to
// unverified or plaintext.
//
// node-postgres facts the deployment must know:
//  (a) pg merges a parsed connection string OVER the config object
//      (pg/lib/connection-parameters.js: `Object.assign({}, config,
//      parse(config.connectionString))`), so a DATABASE_URL carrying
//      `sslmode=`/`sslrootcert=` overrides the `ssl` object built here. Keep
//      TLS out of the URL and use PGSSLROOTCERT. The same holds for the
//      timeouts below: a URL carrying `statement_timeout=` (etc.) silently
//      wins over the DATABASE_*_MS variables. Keep them out of the URL too.
//  (b) With PGSSLROOTCERT unset the config carries no `ssl` key, so pg's own
//      PGSSLMODE handling is untouched (today's behaviour).
//  (c) pg sends `statement_timeout` and `idle_in_transaction_session_timeout`
//      as STARTUP parameters on every new connection. RDS and Postgres accept
//      them, and the deployment connects to RDS directly. A pooler put in
//      front must pass them through: PgBouncer refuses unknown startup
//      parameters unless listed in `ignore_startup_parameters`, and listing
//      them there silently drops the limits; RDS Proxy pins such sessions.
//
// Timeouts (#219), each a whole number of milliseconds; a malformed value
// throws, naming the variable. 0 sets no limit from the app: pg sends nothing
// for a 0 (pg/lib/client.js only sends truthy values), so the database's own
// setting applies — no limit unless the server, database or role sets one.
//  - DATABASE_CONNECT_TIMEOUT_MS (10 s): waiting for a pooled or new
//    connection (pg-pool's `connectionTimeoutMillis`, client side).
//  - DATABASE_STATEMENT_TIMEOUT_MS (30 s): one statement, server side
//    (`statement_timeout`; time spent waiting for locks counts).
//  - DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS (60 s): a session idle inside an
//    open transaction is ended, releasing its locks
//    (`idle_in_transaction_session_timeout`).
import { readFileSync } from "node:fs";
import pg from "pg";
import { isProdRuntime } from "../auth/config";

/** The local compose database. Outside production only: a production build
 * (or NODE_ENV=production, which the app image sets, so the migrate CLI too)
 * without DATABASE_URL refuses to start talking to it (#219). */
export const DEFAULT_DATABASE_URL =
  "postgresql://username:password@localhost:5433/postgis";

export const DEFAULT_CONNECT_TIMEOUT_MS = 10_000;
export const DEFAULT_STATEMENT_TIMEOUT_MS = 30_000;
export const DEFAULT_IDLE_IN_TRANSACTION_TIMEOUT_MS = 60_000;

/** The largest timeout Node and Postgres both take: 2^31 - 1 ms (about 24.8
 * days). Node replaces a larger setTimeout delay with 1 ms (pg-pool's connect
 * timeout would fire at once) and Postgres rejects a larger statement or idle
 * timeout when the connection starts, so a larger value fails at startup (#287). */
export const MAX_TIMEOUT_MS = 2_147_483_647;

/** A whole number of milliseconds from `env[name]`, at most MAX_TIMEOUT_MS;
 * unset or blank → `fallback`. */
function millisFromEnv(
  env: Record<string, string | undefined>,
  name: string,
  fallback: number,
): number {
  const raw = env[name]?.trim();
  if (!raw) return fallback;
  if (!/^\d+$/.test(raw)) {
    throw new Error(
      `${name} must be a whole number of milliseconds (0 for no app-set limit), got "${raw}"`,
    );
  }
  const value = Number(raw);
  if (value > MAX_TIMEOUT_MS) {
    throw new Error(
      `${name} is too large: "${raw}" (at most ${MAX_TIMEOUT_MS} ms, about 24.8 days; ` +
        `0 for no app-set limit)`,
    );
  }
  return value;
}

export function poolConfigFromEnv(
  env: Record<string, string | undefined> = process.env,
  readFile: (path: string) => string = (p) => readFileSync(p, "utf8"),
  prod: boolean = isProdRuntime(),
): pg.PoolConfig {
  if (prod && !env.DATABASE_URL?.trim()) {
    throw new Error(
      "DATABASE_URL is not set; refusing to use the development default in production",
    );
  }
  const config: pg.PoolConfig = {
    connectionString: env.DATABASE_URL ?? DEFAULT_DATABASE_URL,
    connectionTimeoutMillis: millisFromEnv(
      env,
      "DATABASE_CONNECT_TIMEOUT_MS",
      DEFAULT_CONNECT_TIMEOUT_MS,
    ),
    statement_timeout: millisFromEnv(
      env,
      "DATABASE_STATEMENT_TIMEOUT_MS",
      DEFAULT_STATEMENT_TIMEOUT_MS,
    ),
    idle_in_transaction_session_timeout: millisFromEnv(
      env,
      "DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS",
      DEFAULT_IDLE_IN_TRANSACTION_TIMEOUT_MS,
    ),
  };
  const path = env.PGSSLROOTCERT?.trim();
  if (!path) return config;

  let ca: string;
  try {
    ca = readFile(path);
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    throw new Error(`PGSSLROOTCERT: could not read the CA bundle at ${path}: ${msg}`);
  }
  if (!ca.trim()) {
    throw new Error(`PGSSLROOTCERT: the CA bundle at ${path} is empty`);
  }
  config.ssl = { ca, rejectUnauthorized: true };
  return config;
}

function logConnectionError(err: unknown): void {
  // The message only: never the config or the URL, which may carry a password.
  const msg = err instanceof Error ? err.message : String(err);
  console.error(`[db] connection error: ${msg}`);
}

/**
 * Build a pool whose connection errors are logged instead of crashing the
 * process (#219). An `error` event with no listener is thrown by Node, and the
 * database raises one on a connection it drops (restart, failover,
 * pg_terminate_backend). Two listeners are needed:
 *  - `pool.on("error")` covers IDLE connections: pg-pool forwards their errors
 *    to the pool.
 *  - a per-connection listener, attached once when the connection opens,
 *    covers CHECKED-OUT connections (`getClient()`): pg-pool removes its own
 *    listener on checkout, so a connection dropped between two queries of a
 *    transaction would otherwise emit with nobody listening.
 * An idle connection's error reaches both, so the per-connection listener
 * logs only while the connection is checked out, tracked from the pool's
 * `acquire` and `release` events (#287). The pool listener logs the rest,
 * including errors from a connection still being set up, before `connect`.
 * Logging is all either listener does: pg-pool discards the broken connection
 * itself, and a query in flight still rejects to its caller.
 */
export function createPool(config: pg.PoolConfig): pg.Pool {
  const pool = new pg.Pool(config);
  const checkedOut = new WeakSet<object>();
  pool.on("error", logConnectionError);
  pool.on("acquire", (client) => {
    checkedOut.add(client);
  });
  pool.on("release", (_err, client) => {
    checkedOut.delete(client);
  });
  pool.on("connect", (client) => {
    client.on("error", (err) => {
      if (checkedOut.has(client)) logConnectionError(err);
    });
  });
  return pool;
}

let pool: pg.Pool | null = null;

// Built at first use, not module load: DATABASE_URL and PGSSLROOTCERT are read
// from the same process environment either way, which does not change between
// import and first query, so this is equivalent and lets bad TLS config fail
// the first query with a clear message instead of breaking module import.
function getPool(): pg.Pool {
  if (!pool) {
    pool = createPool(poolConfigFromEnv());
  }
  return pool;
}

export async function query<T extends pg.QueryResultRow = pg.QueryResultRow>(
  text: string,
  params?: unknown[],
): Promise<pg.QueryResult<T>> {
  return getPool().query<T>(text, params);
}

export async function getClient(): Promise<pg.PoolClient> {
  return getPool().connect();
}
