// @vitest-environment node
import { describe, it, expect, vi } from "vitest";
import {
  DEFAULT_CONNECT_TIMEOUT_MS,
  DEFAULT_DATABASE_URL,
  DEFAULT_IDLE_IN_TRANSACTION_TIMEOUT_MS,
  DEFAULT_STATEMENT_TIMEOUT_MS,
  poolConfigFromEnv,
} from "@/lib/db/connection";

const DEFAULT_TIMEOUTS = {
  connectionTimeoutMillis: DEFAULT_CONNECT_TIMEOUT_MS,
  statement_timeout: DEFAULT_STATEMENT_TIMEOUT_MS,
  idle_in_transaction_session_timeout: DEFAULT_IDLE_IN_TRANSACTION_TIMEOUT_MS,
};

describe("poolConfigFromEnv", () => {
  it("carries no ssl key when PGSSLROOTCERT is unset or blank", () => {
    expect(poolConfigFromEnv({})).toEqual({
      connectionString: DEFAULT_DATABASE_URL,
      ...DEFAULT_TIMEOUTS,
    });
    expect(
      poolConfigFromEnv({
        DATABASE_URL: "postgresql://u:p@db.example.org:5432/app",
        PGSSLROOTCERT: " ",
      }),
    ).toEqual({
      connectionString: "postgresql://u:p@db.example.org:5432/app",
      ...DEFAULT_TIMEOUTS,
    });
  });

  it("verifies the server certificate against the CA bundle when PGSSLROOTCERT is set", () => {
    const readFile = vi.fn(() => "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n");
    const cfg = poolConfigFromEnv({ PGSSLROOTCERT: "/etc/ssl/rds/global-bundle.pem" }, readFile);
    expect(readFile).toHaveBeenCalledWith("/etc/ssl/rds/global-bundle.pem");
    expect(cfg.ssl).toEqual({
      ca: "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n",
      rejectUnauthorized: true,
    });
  });

  it("fails loudly, naming the path, when the bundle cannot be read", () => {
    const readFile = () => {
      throw new Error("ENOENT");
    };
    expect(() => poolConfigFromEnv({ PGSSLROOTCERT: "/missing.pem" }, readFile)).toThrow(
      /PGSSLROOTCERT.*\/missing\.pem.*ENOENT/,
    );
  });

  it("refuses an empty bundle rather than connecting unverified", () => {
    expect(() => poolConfigFromEnv({ PGSSLROOTCERT: "/empty.pem" }, () => "  \n")).toThrow(
      /PGSSLROOTCERT.*\/empty\.pem.*empty/,
    );
  });
});

// #219: every wait on the database is bounded.
describe("poolConfigFromEnv timeouts", () => {
  it("defaults to 10 s connect, 30 s statement, 60 s idle in transaction", () => {
    expect(DEFAULT_TIMEOUTS).toEqual({
      connectionTimeoutMillis: 10_000,
      statement_timeout: 30_000,
      idle_in_transaction_session_timeout: 60_000,
    });
    expect(poolConfigFromEnv({ DATABASE_CONNECT_TIMEOUT_MS: "  " })).toMatchObject(
      DEFAULT_TIMEOUTS,
    );
  });

  it("takes each limit from its own variable", () => {
    expect(
      poolConfigFromEnv({
        DATABASE_CONNECT_TIMEOUT_MS: "2500",
        DATABASE_STATEMENT_TIMEOUT_MS: " 120000 ",
        DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS: "5000",
      }),
    ).toMatchObject({
      connectionTimeoutMillis: 2500,
      statement_timeout: 120_000,
      idle_in_transaction_session_timeout: 5000,
    });
  });

  it("passes 0 through, so an operator can leave a limit to the database", () => {
    expect(
      poolConfigFromEnv({
        DATABASE_CONNECT_TIMEOUT_MS: "0",
        DATABASE_STATEMENT_TIMEOUT_MS: "0",
        DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS: "0",
      }),
    ).toMatchObject({
      connectionTimeoutMillis: 0,
      statement_timeout: 0,
      idle_in_transaction_session_timeout: 0,
    });
  });

  it.each([
    ["DATABASE_CONNECT_TIMEOUT_MS", "abc"],
    ["DATABASE_STATEMENT_TIMEOUT_MS", "-1"],
    ["DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS", "1.5"],
    ["DATABASE_STATEMENT_TIMEOUT_MS", "30s"],
  ])("refuses a malformed %s (%s), naming the variable", (name, value) => {
    expect(() => poolConfigFromEnv({ [name]: value })).toThrow(
      new RegExp(`${name} must be a whole number of milliseconds.*"${value.replace(".", "\\.")}"`),
    );
  });

  it("refuses a value too large to be exact", () => {
    expect(() =>
      poolConfigFromEnv({ DATABASE_STATEMENT_TIMEOUT_MS: "99999999999999999999" }),
    ).toThrow(/DATABASE_STATEMENT_TIMEOUT_MS is too large/);
  });

  // #287: Node timers and Postgres timeout settings both stop at 2^31 - 1 ms.
  it("accepts 2147483647 ms, the largest value Node and Postgres take", () => {
    expect(
      poolConfigFromEnv({
        DATABASE_CONNECT_TIMEOUT_MS: "2147483647",
        DATABASE_STATEMENT_TIMEOUT_MS: "2147483647",
        DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS: "2147483647",
      }),
    ).toMatchObject({
      connectionTimeoutMillis: 2147483647,
      statement_timeout: 2147483647,
      idle_in_transaction_session_timeout: 2147483647,
    });
  });

  it.each([
    ["DATABASE_CONNECT_TIMEOUT_MS", "2147483648"],
    ["DATABASE_STATEMENT_TIMEOUT_MS", "3000000000"],
    ["DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS", "9007199254740991"],
  ])("refuses %s above 2147483647 ms (%s), naming the limit", (name, value) => {
    expect(() => poolConfigFromEnv({ [name]: value })).toThrow(
      new RegExp(`${name} is too large: "${value}".*2147483647`),
    );
  });
});

// #219: production never falls back to the local compose database.
describe("poolConfigFromEnv DATABASE_URL in production", () => {
  const noFile = () => {
    throw new Error("not read");
  };
  const URL = "postgresql://db.example.org:5432/app";

  it.each([
    ["unset", {}],
    ["empty", { DATABASE_URL: "" }],
    ["blank", { DATABASE_URL: "   " }],
  ])("refuses to start when DATABASE_URL is %s", (_label, env) => {
    expect(() => poolConfigFromEnv(env, noFile, true)).toThrow(
      "DATABASE_URL is not set; refusing to use the development default in production",
    );
  });

  it("uses DATABASE_URL when it is set", () => {
    expect(poolConfigFromEnv({ DATABASE_URL: URL }, noFile, true).connectionString).toBe(URL);
  });

  it("keeps the development default outside production", () => {
    expect(poolConfigFromEnv({}, noFile, false).connectionString).toBe(DEFAULT_DATABASE_URL);
  });

  it("is checked before anything else, so the error names the real problem", () => {
    // A bad timeout would otherwise be reported first.
    expect(() =>
      poolConfigFromEnv({ DATABASE_STATEMENT_TIMEOUT_MS: "abc" }, noFile, true),
    ).toThrow(/DATABASE_URL is not set/);
  });

  it("reads NODE_ENV=production when no flag is passed", () => {
    const before = process.env.NODE_ENV;
    process.env.NODE_ENV = "production";
    try {
      expect(() => poolConfigFromEnv({})).toThrow(/DATABASE_URL is not set/);
    } finally {
      // Assigning undefined would store the string "undefined".
      if (before === undefined) delete process.env.NODE_ENV;
      else process.env.NODE_ENV = before;
    }
  });
});
