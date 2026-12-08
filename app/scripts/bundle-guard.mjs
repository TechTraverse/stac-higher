// Pure logic for the every-page-script guard (issue #233); the CLI is
// check-bundle.mjs, the durable proof is src/__tests__/bundle-guard.test.ts.
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";

export const MAP_MARKER = "maplibregl"; // distinctive string inside the library bundle
export const DEFAULT_BUDGET_BYTES = 400 * 1024;

// Static specifiers only: `from "./x.js"` (import/export ... from) and
// side-effect `import "./x.js"`. Dynamic `import("./x.js")` has a paren, so
// it is not matched and stays lazy.
const STATIC_IMPORT = /(?:\bfrom|\bimport)\s*["'](\.{1,2}\/[^"']+\.js)["']/g;

export function staticImports(src) {
  return [...src.matchAll(STATIC_IMPORT)].map((m) => m[1].replace(/^\.\//, ""));
}

/** Every file the shell loads on every page: AppShell.*.js plus its static import closure. */
export function shellClosure(dir) {
  const files = readdirSync(dir).filter((f) => f.endsWith(".js"));
  const roots = files.filter((f) => /^AppShell\..+\.js$/.test(f));
  const seen = new Map(); // file -> source
  const queue = [...roots];
  while (queue.length) {
    const f = queue.pop();
    if (seen.has(f)) continue;
    const src = readFileSync(join(dir, f), "utf8");
    seen.set(f, src);
    for (const dep of staticImports(src)) if (files.includes(dep)) queue.push(dep);
  }
  return { files, roots, closure: seen };
}

export function checkBundle(dir, { budget = DEFAULT_BUDGET_BYTES } = {}) {
  const { files, roots, closure } = shellClosure(dir);
  const errors = [];
  const sizes = [...closure].map(([f, src]) => [f, Buffer.byteLength(src)]);
  const total = sizes.reduce((n, [, b]) => n + b, 0);
  if (roots.length === 0) errors.push("no AppShell.*.js found: the build layout changed, update this check");
  if (total > budget) errors.push(`shell static closure is ${total} bytes, over the ${budget} budget`);
  for (const [f, src] of closure) {
    if (src.includes(MAP_MARKER)) {
      errors.push(`${f} is in the every-page closure and contains the map library: a map module is statically reachable from the shared entry`);
    }
  }
  const libChunks = files.filter((f) => !closure.has(f) && readFileSync(join(dir, f), "utf8").includes(MAP_MARKER));
  if (roots.length && !libChunks.some((f) => !f.startsWith("maplibre-gl-worker"))) {
    errors.push("no separate lazy chunk contains the map library");
  }
  if (roots.length && !files.some((f) => f.startsWith("maplibre-gl-worker"))) {
    errors.push("maplibre-gl-worker-*.js was not emitted (#178)");
  }
  return { errors, sizes, total, libChunks };
}
