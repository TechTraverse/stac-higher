/**
 * maplibre-gl 6 must be told where its worker is (a 404 otherwise: no vector
 * basemap, map `load` never fires; #178). The URL is passed as `<Map
 * workerUrl>` (react-map-gl applies it after it lazily imports maplibre), and
 * the module must not import maplibre-gl statically, or the whole library
 * lands in the script every page loads (#233).
 */
import { describe, it, expect } from "vitest";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join, relative, resolve } from "node:path";

const repo = resolve(process.cwd(), "..") // vitest runs from app/;
const read = (p: string) => readFileSync(p, "utf8");

function sourceFiles(dir: string, out: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) {
      if (name !== "node_modules" && name !== "dist") sourceFiles(p, out);
    } else if (/\.tsx$/.test(name) && !/\.(test|stories)\.tsx$/.test(name)) {
      out.push(p);
    }
  }
  return out;
}

describe("maplibre worker url", () => {
  it("exports the bundled worker URL", async () => {
    const { MAPLIBRE_WORKER_URL } = await import("@shared/lib/map/maplibre-worker");
    expect(MAPLIBRE_WORKER_URL).toMatch(/maplibre-gl-worker/);
  });

  it("does not import maplibre-gl itself (keeps the library out of the page script)", () => {
    const src = read(join(repo, "packages/shared/src/lib/map/maplibre-worker.ts"));
    expect(src).not.toMatch(/from\s+["']maplibre-gl["']/);
  });

  it("every file that renders a maplibre <Map> passes workerUrl", () => {
    const files = [
      ...sourceFiles(join(repo, "app/src")),
      ...sourceFiles(join(repo, "packages/shared/src")),
    ].filter((f) => /from\s+["']react-map-gl\/maplibre["']/.test(read(f)));
    // Sanity: the glob really finds the known constructors.
    const names = files.map((f) => relative(repo, f));
    expect(names).toContain("packages/shared/src/components/map/StacMap.tsx");
    expect(names).toContain("app/src/components/items/ItemGeometryEditor.tsx");

    const offenders = files.filter((f) => {
      const src = read(f);
      // A default import of the module is the <Map> component.
      const importsMap = /import\s+Map\b[^;]*from\s+["']react-map-gl\/maplibre["']/.test(src);
      return importsMap && !/<Map\b[^>]*\bworkerUrl=/s.test(src);
    });
    expect(offenders.map((f) => relative(repo, f))).toEqual([]);
  });
});
