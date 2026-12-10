/**
 * #258: drive the real ExtensionFields + RJSF (not a hand-written panel body)
 * and build the collection through the form's own save path. The panel reports
 * more than the extension's fields (blank defaults at mount), and the form
 * seeds every panel with the WHOLE `summaries` object, so the save must keep
 * only what an extension owns and still never alter or drop a stored summary.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("@/components/layout/AppShell", () => ({
  AppShell: ({ children }: { children: unknown }) => children,
}));
vi.mock("@/components/extensions/ExtensionPicker", () => ({ ExtensionPicker: () => null }));
vi.mock("@nanostores/react", () => ({ useStore: vi.fn(() => ({ url: "http://localhost:8082" })) }));
vi.mock("@/stores/catalogStore", () => ({ $builtInCatalog: null }));
vi.mock("@/lib/query/collections", () => ({
  useCreateCollection: vi.fn(() => ({ mutate: vi.fn() })),
  useUpdateCollection: vi.fn(() => ({ mutate: vi.fn() })),
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

import { ExtensionFields } from "@/components/extensions/ExtensionFields";
import {
  formToStacCollection,
  loadedAsForm,
  stacCollectionToForm,
} from "@/components/collections/CollectionForm";
import { extensionSchemaKey, panelSchemaInfo } from "@/lib/extensions/panel-schema";
import { mergeCollectionEdit } from "@/lib/stac-api/collectionEdit";
import { collectionFormSchema } from "@/lib/stac-api/schemas";
import type { StacCollection } from "@/lib/stac-api/types";
import { projectionSchemaFixture, PROJECTION_SCHEMA_URL } from "./helpers/projection-fixture";

const fetchMock = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
  const { url } = JSON.parse(String(init?.body)) as { url: string };
  if (url === PROJECTION_SCHEMA_URL) return new Response(JSON.stringify(projectionSchemaFixture));
  return new Response(JSON.stringify({ error: "unreachable" }), { status: 502 });
});
beforeEach(() => vi.stubGlobal("fetch", fetchMock));

const collection = (summaries?: Record<string, unknown>): StacCollection =>
  ({
    type: "Collection",
    stac_version: "1.0.0",
    id: "c1",
    description: "d",
    license: "proprietary",
    extent: {
      spatial: { bbox: [[-10, -10, 10, 10]] },
      temporal: { interval: [["2024-01-01T00:00:00Z", null]] },
    },
    links: [],
    stac_extensions: [PROJECTION_SCHEMA_URL],
    ...(summaries ? { summaries } : {}),
  }) as unknown as StacCollection;

/** Mount the real panel, return everything RJSF emitted plus the schema cache. */
async function mountPanel(seed: Record<string, unknown>) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const emitted: Record<string, unknown>[] = [];
  render(
    <QueryClientProvider client={client}>
      <ExtensionFields
        schemaUrls={[PROJECTION_SCHEMA_URL]}
        value={{ [PROJECTION_SCHEMA_URL]: seed }}
        onChange={(d) => emitted.push(d[PROJECTION_SCHEMA_URL])}
      />
    </QueryClientProvider>,
  );
  await waitFor(() => expect(client.getQueryData(extensionSchemaKey(PROJECTION_SCHEMA_URL))).toBeDefined());
  await new Promise((r) => setTimeout(r, 50));
  return { emitted, client };
}

/** Save the way CollectionForm does, with the panel's last emitted value. */
async function save(original: StacCollection, edit?: (panel: Record<string, unknown>) => Record<string, unknown>) {
  const form = stacCollectionToForm(original);
  const { emitted, client } = await mountPanel(form.extension_properties![PROJECTION_SCHEMA_URL]);
  expect(emitted.length).toBeGreaterThan(0); // RJSF reported on mount
  const panel = emitted[emitted.length - 1];
  form.extension_properties![PROJECTION_SCHEMA_URL] = edit ? edit(panel) : panel;
  const opts = {
    schema: (url: string) => panelSchemaInfo(client.getQueryData(extensionSchemaKey(url))),
    stored: original.summaries,
    seeded: () => new Set(Object.keys(original.summaries ?? {})),
  };
  const edited = formToStacCollection(collectionFormSchema.parse(form) as never, "1.0.0", opts);
  return {
    emitted,
    edited,
    saved: mergeCollectionEdit({ loaded: loadedAsForm(original, opts), edited, latest: original }),
  };
}

describe("real RJSF panel output in a collection", () => {
  it("a no-op save of a collection with extension summaries changes nothing", async () => {
    const original = collection({
      "proj:code": ["EPSG:32633"],
      "proj:shape": [[512, 512]],
      platform: ["sentinel-2a"],
    });
    const { saved } = await save(original);
    expect(JSON.parse(JSON.stringify(saved))).toEqual(JSON.parse(JSON.stringify(original)));
  });

  it("a collection with no summaries gets none from an untouched panel", async () => {
    const original = collection();
    const { emitted, saved } = await save(original);
    // The panel really does emit non-empty padding that must not be written.
    expect(emitted.some((e) => Object.keys(e).length > 0)).toBe(true);
    expect(saved.summaries).toBeUndefined();
  });

  it("writes only the extension's own fields, and keeps keys no panel owns", async () => {
    const original = collection({ platform: ["sentinel-2a"] });
    const { edited, saved } = await save(original, (panel) => ({
      ...panel,
      "proj:code": "EPSG:4326",
      type: "Feature",
      properties: {},
      stac_extensions: [],
    }));
    expect(Object.keys(edited.summaries ?? {})).toEqual(["proj:code"]);
    expect(saved.summaries).toEqual({ platform: ["sentinel-2a"], "proj:code": "EPSG:4326" });
  });
});
