/**
 * maplibre-gl 6 must be told where its worker is: by default it looks for
 * `maplibre-gl-worker.mjs` next to its own module, which does not exist once
 * Vite has bundled maplibre (a 404 in dev and in the production build: no
 * vector basemap, and the map's `load` never fires).
 *
 * The URL is passed as `<Map workerUrl>` (react-map-gl applies it after it
 * lazily imports maplibre). The module must not import maplibre-gl statically,
 * or the whole library lands in the script every page loads.
 */
import { describe, it, expect } from "vitest";
import { readFileSync } from "node:fs";

const read = (p: string) => readFileSync(new URL(p, import.meta.url), "utf8");

describe("maplibre worker url", () => {
  it("exports the bundled worker URL", async () => {
    const { MAPLIBRE_WORKER_URL } = await import("@shared/lib/map/maplibre-worker");
    expect(MAPLIBRE_WORKER_URL).toMatch(/maplibre-gl-worker/);
  });

  it("does not import maplibre-gl itself (keeps the library out of the page script)", () => {
    const src = read("../../../packages/shared/src/lib/map/maplibre-worker.ts");
    expect(src).not.toMatch(/from\s+["']maplibre-gl["']/);
  });

  it("is passed as workerUrl by every module that constructs a <Map>", () => {
    expect(read("../../../packages/shared/src/components/map/StacMap.tsx")).toContain(
      "workerUrl={MAPLIBRE_WORKER_URL}",
    );
    expect(read("../components/items/ItemGeometryEditor.tsx")).toContain(
      "workerUrl={MAPLIBRE_WORKER_URL}",
    );
  });
});
