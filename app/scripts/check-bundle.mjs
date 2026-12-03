#!/usr/bin/env node
// Guards the every-page script: `AppShell.*.js` is loaded by every page, so it
// must stay small and must not contain the map library (issue #233: after the
// #180 worker fix a static `import "maplibre-gl"` pulled ~1 MB into it).
// Run after `astro build`; wired into the root `npm run verify`.
import { readdirSync, readFileSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const MAX_BYTES = 450 * 1024;
const MAP_MARKER = "maplibregl"; // distinctive string inside the library bundle
const dir = join(dirname(fileURLToPath(import.meta.url)), "../dist/client/_astro");

const js = readdirSync(dir).filter((f) => f.endsWith(".js"));
const shared = js.filter((f) => /^AppShell\..+\.js$/.test(f));
const errors = [];

if (shared.length === 0) errors.push("no AppShell.*.js found: the build layout changed, update this check");
for (const f of shared) {
  const src = readFileSync(join(dir, f), "utf8");
  const bytes = Buffer.byteLength(src);
  console.log(`${f}: ${(bytes / 1024).toFixed(0)} KB (limit ${MAX_BYTES / 1024} KB)`);
  if (bytes > MAX_BYTES) errors.push(`${f} is ${bytes} bytes, over ${MAX_BYTES}`);
  if (src.includes(MAP_MARKER)) errors.push(`${f} contains the map library: a map module is statically reachable from the shared entry`);
}

// The library and its worker must still exist as their own files (the #178 fix).
const libChunks = js.filter((f) => !shared.includes(f) && readFileSync(join(dir, f), "utf8").includes(MAP_MARKER));
if (!libChunks.some((f) => !f.startsWith("maplibre-gl-worker"))) errors.push("no separate chunk contains the map library");
if (!js.some((f) => f.startsWith("maplibre-gl-worker"))) errors.push("maplibre-gl-worker-*.js was not emitted (#178)");

if (errors.length) {
  console.error(errors.map((e) => `check-bundle: ${e}`).join("\n"));
  process.exit(1);
}
console.log(`check-bundle: ok (map library in ${libChunks.join(", ")})`);
