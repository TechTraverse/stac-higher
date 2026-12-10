/**
 * #229 R1-R3: mount the real item edit form (real seeding, real
 * ExtensionFields + RJSF) and save. Only the page chrome, the map editor, the
 * network and the mutation hook are replaced.
 */
process.env.TZ = "America/Chicago";

import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, fireEvent } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const updateSpy = vi.fn();
let stored: unknown;

vi.mock("@/components/layout/AppShell", () => ({
  AppShell: ({ children }: { children: unknown }) => children,
}));
vi.mock("@/components/items/ItemGeometryEditor", () => ({ ItemGeometryEditor: () => null }));
vi.mock("@/components/items/AssetUpload", () => ({ AssetUpload: () => null }));
vi.mock("@/components/extensions/ExtensionPicker", () => ({ ExtensionPicker: () => null }));
vi.mock("@/lib/map/bbox", () => ({ geometryToBbox: vi.fn(() => [0, 0, 1, 1]) }));
vi.mock("@nanostores/react", () => ({ useStore: vi.fn(() => ({ url: "http://localhost:8082" })) }));
vi.mock("@/stores/catalogStore", () => ({ $builtInCatalog: null }));
vi.mock("@/lib/query/items", () => ({
  useCreateItem: () => ({ mutate: vi.fn() }),
  useUpdateItem: () => ({ mutate: updateSpy }),
}));
vi.mock("@/lib/stac-api/items", () => ({ getItem: async () => structuredClone(stored) }));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

import { ItemFormPage } from "@/components/items/ItemForm";
import type { StacItem } from "@/lib/stac-api/types";
import {
  projectionSchemaFixture,
  projItemProperties,
  PROJECTION_SCHEMA_URL,
} from "./helpers/projection-fixture";

const VERSION = "https://stac-extensions.github.io/version/v1.2.0/schema.json";
const TIMESTAMPS = "https://stac-extensions.github.io/timestamps/v1.1.0/schema.json";
const XARRAY = "https://stac-extensions.github.io/xarray-assets/v1.0.0/schema.json";

const SCHEMAS: Record<string, unknown> = {
  [PROJECTION_SCHEMA_URL]: projectionSchemaFixture,
  [VERSION]: {
    title: "Versioning Indicators Extension",
    type: "object",
    properties: {
      version: { type: "string", title: "Version" },
      deprecated: { type: "boolean", title: "Deprecated", default: false },
    },
  },
  [TIMESTAMPS]: {
    title: "Timestamps Extension",
    type: "object",
    properties: {
      published: { type: "string", title: "Published" },
      expires: { type: "string", title: "Expires" },
    },
  },
  [XARRAY]: {
    title: "Xarray Assets",
    type: "object",
    properties: {
      "xarray:dims": { type: "array", title: "Dims", minItems: 1, items: { type: "string" } },
    },
  },
};

let failSchemas = false;
beforeEach(() => {
  updateSpy.mockReset();
  failSchemas = false;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).includes("resolve-schema")) {
        if (failSchemas) return new Response(JSON.stringify({ error: "down" }), { status: 502 });
        const { url } = JSON.parse(String(init?.body)) as { url: string };
        return new Response(JSON.stringify(SCHEMAS[url] ?? {}));
      }
      return new Response("[]");
    }),
  );
});

const makeItem = (extensions: string[], properties: Record<string, unknown>): StacItem =>
  ({
    type: "Feature",
    stac_version: "1.0.0",
    stac_extensions: extensions,
    id: "i1",
    geometry: null,
    properties: { datetime: "2024-01-15T12:34:56Z", title: "T", ...properties },
    links: [{ rel: "self", href: "https://x/y" }],
    assets: {},
    collection: "col",
  }) as unknown as StacItem;

async function open(item: StacItem) {
  stored = structuredClone(item);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <ItemFormPage collectionId="col" existingItem={item} />
    </QueryClientProvider>,
  );
  if (!failSchemas) {
    await waitFor(() =>
      expect(client.getQueryData(["extension-schema", item.stac_extensions![0]])).toBeDefined(),
    );
  }
  await new Promise((r) => setTimeout(r, 100));
  return client;
}

async function save(): Promise<StacItem> {
  fireEvent.click(screen.getByRole("button", { name: /Update Item/ }));
  await waitFor(() => expect(updateSpy).toHaveBeenCalled());
  return updateSpy.mock.calls[0][0].data as StacItem;
}

const json = (v: unknown) => JSON.parse(JSON.stringify(v));

describe("no-op save through the real form", () => {
  it("version extension: stored values the panel would default are kept", async () => {
    const item = makeItem([VERSION], { version: "1", deprecated: true });
    await open(item);
    expect(JSON.stringify((await save()).properties)).toBe(JSON.stringify(item.properties));
  });

  it("projection: a stored proj:geometry gains no nulls", async () => {
    const { datetime: _d, ...props } = projItemProperties;
    const item = makeItem([PROJECTION_SCHEMA_URL], props);
    await open(item);
    expect(JSON.stringify(await save())).toBe(JSON.stringify(item));
  });

  it("xarray-style array with minItems is not padded", async () => {
    const item = makeItem([XARRAY], { "xarray:dims": ["t"] });
    await open(item);
    expect(JSON.stringify((await save()).properties)).toBe(JSON.stringify(item.properties));
  });

  it("schema failed to load: save is unchanged", async () => {
    failSchemas = true;
    const item = makeItem([VERSION], { version: "1", deprecated: true });
    await open(item);
    expect(JSON.stringify(await save())).toBe(JSON.stringify(item));
  });
});

describe("login-proxy fields (#259)", () => {
  const AUTH = "https://stac-extensions.github.io/authentication/v1.1.0/schema.json";
  const OIDC = {
    type: "openIdConnect",
    openIdConnectUrl: "http://localhost:8180/realms/r/.well-known/openid-configuration",
  };

  it("an item shown decorated saves without the extension or auth:schemes", async () => {
    const original = makeItem([VERSION], { version: "1", deprecated: true });
    const shown = makeItem([VERSION, AUTH], {
      version: "1",
      deprecated: true,
      "auth:schemes": { oidc: OIDC },
    });
    await open(shown);
    stored = structuredClone(shown); // the re-read is decorated too
    expect(JSON.stringify(await save())).toBe(JSON.stringify(original));
  });

  it("the form lists no auth property row for the proxy's scheme", async () => {
    await open(makeItem([VERSION, AUTH], { version: "1", "auth:schemes": { oidc: OIDC } }));
    expect(screen.queryByDisplayValue("auth:schemes")).toBeNull();
  });
});

describe("timestamps: one editor per property", () => {
  const item = () => makeItem([TIMESTAMPS], { published: "2024-01-01T00:00:00Z" });

  it("published lives in the panel only, not the generic list", async () => {
    await open(item());
    expect(screen.getAllByDisplayValue("2024-01-01T00:00:00Z")).toHaveLength(1);
  });

  it("an edit saves", async () => {
    await open(item());
    fireEvent.change(screen.getByDisplayValue("2024-01-01T00:00:00Z"), {
      target: { value: "2025-02-02T00:00:00Z" },
    });
    expect((await save()).properties.published).toBe("2025-02-02T00:00:00Z");
  });

  it("clearing removes it", async () => {
    await open(item());
    fireEvent.change(screen.getByDisplayValue("2024-01-01T00:00:00Z"), { target: { value: "" } });
    expect((await save()).properties).not.toHaveProperty("published");
  });
});

describe("editing one element of a positional array (P1)", () => {
  it("keeps the null members in place", async () => {
    const item = makeItem([XARRAY], { "xarray:dims": ["a", null, "c"] });
    await open(item);
    fireEvent.change(screen.getByDisplayValue("a"), { target: { value: "z" } });
    expect((await save()).properties["xarray:dims"]).toEqual(["z", null, "c"]);
  });
});

describe("time handling through the real form (#263)", () => {
  it.each(["2024-01-15T12:34:56.500000Z", "2024-01-15T14:34:56+02:00"])(
    "an untouched stored %s is saved unchanged",
    async (datetime) => {
      const item = makeItem([VERSION], { version: "1", datetime });
      await open(item);
      expect((await save()).properties.datetime).toBe(datetime);
    },
  );

  it("a new item defaults to the current UTC minute", async () => {
    const before = new Date().toISOString().slice(0, 16);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <ItemFormPage collectionId="col" />
      </QueryClientProvider>,
    );
    const value = (screen.getByLabelText(/Datetime \(UTC\)/) as HTMLInputElement).value;
    const after = new Date().toISOString().slice(0, 16);
    expect([before, after]).toContain(value);
  });
});
