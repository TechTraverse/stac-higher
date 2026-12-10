// @vitest-environment node
// `npm run setup` (#221): a development CREDENTIALS_MASTER_KEY for trying the
// project out, generated on the host, never overwriting an existing key.
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import {
  GENERATED_NOTICE,
  generateKey,
  keyProblem,
  planEnv,
} from "../../../scripts/dev-setup.mjs";

const EXAMPLE = readFileSync(new URL("../../../.env.example", import.meta.url), "utf8");
const FIXED = Buffer.alloc(32, 7).toString("base64");
const keyIn = (text: string) => text.match(/^CREDENTIALS_MASTER_KEY=(.*)$/m)?.[1];

describe("generateKey", () => {
  it("is 32 random bytes in standard base64, as the pipeline requires", () => {
    const key = generateKey();
    expect(key).toMatch(/^[A-Za-z0-9+/]{43}=$/);
    expect(Buffer.from(key, "base64")).toHaveLength(32);
    expect(generateKey()).not.toBe(key);
  });
});

describe("keyProblem", () => {
  it("accepts a standard base64 32-byte key", () => {
    expect(keyProblem(FIXED)).toBeNull();
  });

  it("names base64url, which the app accepts and the pipeline refuses", () => {
    const url = Buffer.alloc(32, 0xfb).toString("base64url");
    expect(url).toMatch(/[-_]/);
    expect(keyProblem(url)).toMatch(/base64url/);
  });

  it("refuses a key of the wrong length", () => {
    expect(keyProblem(Buffer.alloc(16, 1).toString("base64"))).toMatch(/32 random bytes/);
  });
});

describe("planEnv", () => {
  it("first run: creates .env from the real .env.example with a generated key", () => {
    expect(keyIn(EXAMPLE)).toBe(""); // the template ships a blank key

    const plan = planEnv(null, EXAMPLE, () => FIXED);

    expect(plan.action).toBe("created");
    expect(keyIn(plan.text!)).toBe(FIXED);
    expect(plan.text!.match(/^CREDENTIALS_MASTER_KEY=/gm)).toHaveLength(1);
    // Everything else is the template, line for line.
    expect(plan.text!.replace(FIXED, "")).toBe(EXAMPLE);
    expect(plan.message).toContain(GENERATED_NOTICE);
    expect(plan.message).toMatch(/Never use this key outside local development/);
  });

  it("fills a blank key and leaves the rest of .env alone", () => {
    const env = "SAFE_FETCH_ALLOW_HOSTS=localhost\nCREDENTIALS_MASTER_KEY=\nOTHER=1\n";

    const plan = planEnv(env, EXAMPLE, () => FIXED);

    expect(plan.action).toBe("filled");
    expect(plan.text).toBe(`SAFE_FETCH_ALLOW_HOSTS=localhost\nCREDENTIALS_MASTER_KEY=${FIXED}\nOTHER=1\n`);
    expect(plan.message).toBe(GENERATED_NOTICE);
  });

  it("appends the key when .env has no key line", () => {
    const plan = planEnv("OTHER=1", EXAMPLE, () => FIXED);
    expect(plan.action).toBe("filled");
    expect(plan.text).toBe(`OTHER=1\nCREDENTIALS_MASTER_KEY=${FIXED}\n`);
  });

  it("ignores a commented-out key line", () => {
    const plan = planEnv(`# CREDENTIALS_MASTER_KEY=${FIXED}\n`, EXAMPLE, () => "NEW");
    expect(plan.action).toBe("filled");
    expect(keyIn(plan.text!)).toBe("NEW");
  });

  it("never overwrites a valid key", () => {
    const env = `CREDENTIALS_MASTER_KEY=${FIXED}\n`;
    const plan = planEnv(env, EXAMPLE, () => {
      throw new Error("must not generate");
    });
    expect(plan.action).toBe("kept");
    expect(plan.text).toBeNull();
  });

  it("never overwrites an invalid key, and says why it is invalid", () => {
    const url = Buffer.alloc(32, 0xfb).toString("base64url");
    const plan = planEnv(`CREDENTIALS_MASTER_KEY=${url}\n`, EXAMPLE, () => {
      throw new Error("must not generate");
    });
    expect(plan.action).toBe("invalid");
    expect(plan.text).toBeNull();
    expect(plan.message).toMatch(/base64url/);
    expect(plan.message).toMatch(/Not overwriting/);
    expect(plan.message).not.toContain(url); // never echo the secret
  });
});
