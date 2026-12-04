/**
 * #229: drive the real ExtensionFields + RJSF (not a hand-written panel body)
 * and save through the item edit path. RJSF reports blank defaults at mount
 * (`proj:bbox: [undefined x4]`, ...) that must never reach the saved item.
 */
process.env.TZ = "America/Chicago";

import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("@/components/layout/AppShell", () => ({
  AppShell: ({ children }: { children: unknown }) => children,
}));
vi.mock("@/components/items/ItemGeometryEditor", () => ({ ItemGeometryEditor: () => null }));
vi.mock("@/components/extensions/ExtensionPicker", () => ({ ExtensionPicker: () => null }));
vi.mock("@/lib/map/bbox", () => ({ geometryToBbox: vi.fn(() => [0, 0, 1, 1]) }));
vi.mock("@nanostores/react", () => ({ useStore: vi.fn(() => ({ url: "http://localhost:8082" })) }));
vi.mock("@/stores/catalogStore", () => ({ $builtInCatalog: null }));
vi.mock("@/lib/query/items", () => ({
  useCreateItem: vi.fn(() => ({ mutate: vi.fn() })),
  useUpdateItem: vi.fn(() => ({ mutate: vi.fn() })),
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

import { ExtensionFields } from "@/components/extensions/ExtensionFields";
import { formToStacItem, loadedAsForm, stacItemToForm } from "@/components/items/ItemForm";
import { extensionSchemaKey, panelSchemaInfo } from "@/lib/extensions/panel-schema";
import { mergeItemEdit, panelProperties } from "@/lib/stac-api/itemEdit";
import { itemFormSchema } from "@/lib/stac-api/schemas";
import type { StacItem } from "@/lib/stac-api/types";
import {
  projectionSchemaFixture,
  PROJECTION_SCHEMA_URL,
} from "./helpers/projection-fixture";

const fetchMock = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
  const { url } = JSON.parse(String(init?.body)) as { url: string };
  if (url === PROJECTION_SCHEMA_URL) return new Response(JSON.stringify(projectionSchemaFixture));
  return new Response(JSON.stringify({ error: "unreachable" }), { status: 502 });
});
beforeEach(() => vi.stubGlobal("fetch", fetchMock));

const item = (): StacItem =>
  ({
    type: "Feature",
    stac_version: "1.0.0",
    stac_extensions: [PROJECTION_SCHEMA_URL],
    id: "p1",
    geometry: null,
    properties: { datetime: "2024-01-15T12:34:56Z", title: "T", "proj:epsg": 4326 },
    links: [],
    assets: {},
    collection: "col",
  }) as unknown as StacItem;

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

describe("real RJSF panel output", () => {
  it("a no-op save of a projection item writes no nulls or extra keys", async () => {
    const original = item();
    const form = stacItemToForm(original);
    const { emitted, client } = await mountPanel(form.extension_properties![PROJECTION_SCHEMA_URL]);
    expect(emitted.length).toBeGreaterThan(0); // RJSF reported on mount
    form.extension_properties![PROJECTION_SCHEMA_URL] = emitted[emitted.length - 1];

    const schema = (url: string) =>
      panelSchemaInfo(client.getQueryData(extensionSchemaKey(url)));
    const edited = formToStacItem(itemFormSchema.parse(form), "col", "1.0.0", {
      schema,
      stored: original.properties,
    });
    const saved = mergeItemEdit({
      loaded: loadedAsForm(original, "col"),
      edited,
      latest: original,
    });
    expect(JSON.parse(JSON.stringify(saved))).toEqual(JSON.parse(JSON.stringify(original)));
  });
});

describe("panelProperties", () => {
  const TS = "https://stac-extensions.github.io/timestamps/v1.1.0/schema.json";
  const VER = "https://stac-extensions.github.io/version/v1.2.0/schema.json";

  it("saves edits to unprefixed fields of a timestamps extension (schema allow-list)", () => {
    const schema = { keys: ["published", "expires", "unpublished"], defaults: {} };
    expect(
      panelProperties(TS, { published: "2024-01-01T00:00:00Z", type: "Feature", properties: {} }, { schema }),
    ).toEqual({ published: "2024-01-01T00:00:00Z" });
  });

  it("saves edits to unprefixed fields of a version extension", () => {
    const schema = { keys: ["version", "deprecated"], defaults: {} };
    expect(panelProperties(VER, { version: "2", deprecated: true }, { schema })).toEqual({
      version: "2",
      deprecated: true,
    });
  });

  it("never writes item-level keys even when a schema names them", () => {
    const schema = { keys: ["type", "properties", "id"], defaults: {} };
    expect(panelProperties(TS, { type: "Feature", properties: {}, id: "x" }, { schema })).toEqual({});
  });

  it("drops blank values, nested blanks and untouched schema defaults the item did not store", () => {
    const schema = { keys: ["eo:a", "eo:b", "eo:c", "eo:d"], defaults: { "eo:d": 5 } };
    const url = "https://stac-extensions.github.io/eo/v1.0.0/schema.json";
    expect(
      panelProperties(
        url,
        { "eo:a": [undefined, undefined], "eo:b": { x: [undefined] }, "eo:c": 0, "eo:d": 5 },
        { schema },
      ),
    ).toEqual({ "eo:c": 0 });
    // stored keys survive, even blank
    expect(panelProperties(url, { "eo:d": 5 }, { schema, stored: { "eo:d": 5 } })).toEqual({ "eo:d": 5 });
  });
});
