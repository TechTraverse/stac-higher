#!/usr/bin/env node
// `npm run setup` (#221): prepare the root `.env` for trying the project out.
//
// - No `.env`: copy `.env.example` and write a freshly generated development
//   CREDENTIALS_MASTER_KEY into it.
// - `.env` with a blank (or absent) key: fill in just the key.
// - A key already set: never overwrite it (saved connections depend on it);
//   check its format and exit 1 when the pipeline would refuse it.
//
// The key is generated here, on the host, never inside a container: the app
// (started from this shell) and the pipeline (a compose container) must share
// it, a container-generated key is lost when the container is recreated, and
// storing it in the database would defeat the encryption. Deployments supply
// their own key; nothing here is for production.
//
// Node built-ins only. The pure functions are exported for the app's vitest
// suite (app/src/__tests__/dev-setup.test.ts).

import { randomBytes } from "node:crypto";
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

export const KEY_NAME = "CREDENTIALS_MASTER_KEY";
const KEY_LINE = /^CREDENTIALS_MASTER_KEY=(.*)$/m;
// What the pipeline accepts: standard base64 (with padding) of exactly 32 bytes.
const STANDARD_32 = /^[A-Za-z0-9+/]{43}=$/;

export const GENERATED_NOTICE = [
  "Generated a development CREDENTIALS_MASTER_KEY in .env for trying out the project.",
  "Keep this .env: changing the key makes saved connections unreadable.",
  "Never use this key outside local development.",
].join("\n");

export function generateKey() {
  return randomBytes(32).toString("base64");
}

/** Why the pipeline would refuse `value`, or null when it is usable. */
export function keyProblem(value) {
  if (STANDARD_32.test(value)) return null;
  if (/[-_]/.test(value)) {
    return (
      "it looks like base64url ('-' or '_'). The app accepts that, but the " +
      "pipeline only takes standard base64, so it would refuse to start."
    );
  }
  return "it is not 32 random bytes in standard base64 (44 characters ending in '=').";
}

/**
 * Decide what to do with the current `.env` text. Pure: no file access.
 *
 * @param {string | null} envText  the current `.env`, or null when absent
 * @param {string} exampleText     `.env.example`
 * @param {() => string} makeKey   key generator (injected by tests)
 * @returns {{ action: "created" | "filled" | "kept" | "invalid", text: string | null, message: string }}
 *   `text` is the new `.env` content to write, or null to leave it alone.
 */
export function planEnv(envText, exampleText, makeKey = generateKey) {
  if (envText === null) {
    const key = makeKey();
    const text = KEY_LINE.test(exampleText)
      ? exampleText.replace(KEY_LINE, `${KEY_NAME}=${key}`)
      : `${exampleText.replace(/\n*$/, "\n")}${KEY_NAME}=${key}\n`;
    return { action: "created", text, message: `Created .env from .env.example.\n${GENERATED_NOTICE}` };
  }
  const match = envText.match(KEY_LINE);
  const current = match ? match[1].trim() : "";
  if (current === "") {
    const key = makeKey();
    const text = match
      ? envText.replace(KEY_LINE, `${KEY_NAME}=${key}`)
      : `${envText.replace(/\n*$/, "\n")}${KEY_NAME}=${key}\n`;
    return { action: "filled", text, message: GENERATED_NOTICE };
  }
  const problem = keyProblem(current);
  if (problem) {
    return {
      action: "invalid",
      text: null,
      message:
        `.env already sets ${KEY_NAME}, but ${problem}\n` +
        "Not overwriting it: connections saved with it depend on it. Replace it " +
        "yourself (connections saved with the old key must then be recreated), " +
        "or delete the line and run `npm run setup` again.",
    };
  }
  return { action: "kept", text: null, message: `.env already has a valid ${KEY_NAME}; left unchanged.` };
}

function main() {
  const root = join(dirname(fileURLToPath(import.meta.url)), "..");
  const envPath = join(root, ".env");
  const examplePath = join(root, ".env.example");
  const envText = existsSync(envPath) ? readFileSync(envPath, "utf8") : null;
  const plan = planEnv(envText, readFileSync(examplePath, "utf8"));
  if (plan.text !== null) {
    // Owner-only: the file now holds a secret.
    writeFileSync(envPath, plan.text, { mode: 0o600 });
  }
  if (plan.action === "invalid") {
    console.error(plan.message);
    process.exitCode = 1;
  } else {
    console.log(plan.message);
  }
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  main();
}
