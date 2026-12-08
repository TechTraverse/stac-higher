#!/usr/bin/env node
// Run after `astro build`; wired into the root `npm run verify`.
// Guards the every-page script: AppShell.*.js and everything it statically
// imports must stay under budget and free of the map library (#233).
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { checkBundle } from "./bundle-guard.mjs";

const dir = join(dirname(fileURLToPath(import.meta.url)), "../dist/client/_astro");
const { errors, sizes, total, libChunks } = checkBundle(dir);
for (const [f, b] of sizes) console.log(`  ${f}: ${(b / 1024).toFixed(0)} KB`);
console.log(`check-bundle: every-page closure ${sizes.length} files, ${total} bytes (${(total / 1024).toFixed(0)} KB)`);
if (errors.length) {
  console.error(errors.map((e) => `check-bundle: ${e}`).join("\n"));
  process.exit(1);
}
console.log(`check-bundle: ok (map library lazy in ${libChunks.join(", ")})`);
