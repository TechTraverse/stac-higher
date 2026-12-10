// Run under a non-UTC zone (must be set before any Date is used): the old
// code shifted the stored time by the browser's offset on every save (#229).
process.env.TZ = "America/Chicago";

import { describe, it, expect, vi } from "vitest";

vi.mock("@/components/layout/AppShell", () => ({
  AppShell: ({ children }: { children: unknown }) => children,
}));
vi.mock("@/components/items/ItemGeometryEditor", () => ({ ItemGeometryEditor: () => null }));
vi.mock("@/components/extensions/ExtensionPicker", () => ({ ExtensionPicker: () => null }));
vi.mock("@/components/extensions/ExtensionFields", () => ({ ExtensionFields: () => null }));
vi.mock("@stac-higher/shared", () => ({ JsonViewer: () => null }));
vi.mock("@/lib/map/bbox", () => ({ geometryToBbox: vi.fn(() => [0, 0, 1, 1]) }));
vi.mock("@nanostores/react", () => ({ useStore: vi.fn(() => ({ url: "http://localhost:8082" })) }));
vi.mock("@/stores/catalogStore", () => ({ $builtInCatalog: null }));
vi.mock("@/lib/query/items", () => ({
  useCreateItem: vi.fn(() => ({ mutate: vi.fn() })),
  useUpdateItem: vi.fn(() => ({ mutate: vi.fn() })),
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

import { formToStacItem, loadedAsForm, stacItemToForm } from "@/components/items/ItemForm";
import {
  extensionPrefix,
  reconcileExtensions,
  mergeItemEdit,
} from "@/lib/stac-api/itemEdit";
import { itemFormSchema, type ItemFormData } from "@/lib/stac-api/schemas";
import type { StacItem } from "@/lib/stac-api/types";
import { PROXY_AUTH_EXTENSION } from "@/lib/stac-api/proxyDecoration";

const EO = "https://stac-extensions.github.io/eo/v1.0.0/schema.json";
const VIEW = "https://stac-extensions.github.io/view/v1.0.0/schema.json";

const original = (): StacItem =>
  ({
    type: "Feature",
    stac_version: "1.0.0",
    stac_extensions: [EO, VIEW],
    id: "item-1",
    geometry: { type: "Point", coordinates: [1, 2] },
    bbox: [1, 2, 1, 2],
    properties: {
      datetime: "2024-01-15T12:34:56Z",
      title: "Original",
      "eo:cloud_cover": 20,
      "eo:gsd": 10,
      "view:off_nadir": 3,
      "vendor:secret": { a: 1 },
      _internal: "x",
    },
    links: [{ rel: "self", href: "https://example.com/items/item-1" }],
    assets: {
      data: { href: "https://example.com/a.tif", type: "image/tiff", "raster:bands": [{ nodata: 0 }] },
    },
    collection: "col",
    "custom:top": { keep: true },
  }) as unknown as StacItem;

/** What a submit does: schema-parse the form values, then build the item. */
function submit(item: StacItem, edit: (form: ItemFormData) => void = () => {}): StacItem {
  const form = stacItemToForm(item);
  edit(form);
  const parsed = itemFormSchema.parse(form);
  const edited = formToStacItem(parsed, "col", item.stac_version, { stored: item.properties });
  return mergeItemEdit({ loaded: loadedAsForm(item, "col"), edited, latest: item });
}

describe("extensionPrefix", () => {
  it("reads the prefix from the conventional URL layout", () => {
    expect(extensionPrefix(EO)).toBe("eo");
    expect(extensionPrefix("https://x.org/projection/v2.0.0-beta.1/schema.json")).toBe("proj");
    expect(extensionPrefix("https://example.com/custom.json")).toBeNull();
  });
});

describe("item edit round trip", () => {
  it("a load -> save with no edits is equivalent to the original", () => {
    const item = original();
    expect(submit(item)).toEqual(original());
  });

  it("keeps links, seconds, unknown properties and top-level fields", () => {
    const saved = submit(original());
    expect(saved.links).toHaveLength(1);
    expect(saved.properties.datetime).toBe("2024-01-15T12:34:56Z");
    expect(saved.properties["vendor:secret"]).toEqual({ a: 1 });
    expect(saved.properties._internal).toBe("x");
    expect((saved as unknown as Record<string, unknown>)["custom:top"]).toEqual({ keep: true });
    expect(saved.assets.data).toMatchObject({ "raster:bands": [{ nodata: 0 }] });
  });

  it("keeps a time range and a null datetime", () => {
    const item = original();
    item.properties = {
      datetime: null,
      start_datetime: "2024-01-01T00:00:00Z",
      end_datetime: "2024-01-31T23:59:59Z",
    };
    item.stac_extensions = [];
    expect(submit(item)).toEqual(item);
  });

  it("keeps the range when the user sets a datetime", () => {
    const item = original();
    item.properties = { datetime: null, start_datetime: "2024-01-01T00:00:00Z", end_datetime: "2024-01-31T00:00:00Z" };
    const saved = submit(item, (f) => (f.datetime = "2024-01-10T08:00:00"));
    expect(saved.properties.datetime).toBe("2024-01-10T08:00:00Z");
    expect(saved.properties.start_datetime).toBe("2024-01-01T00:00:00Z");
    expect(saved.properties.end_datetime).toBe("2024-01-31T00:00:00Z");
  });

  it("reads an edited time as UTC (no zone shift)", () => {
    const saved = submit(original(), (f) => (f.datetime = "2024-01-15T09:00:00"));
    expect(saved.properties.datetime).toBe("2024-01-15T09:00:00Z");
  });

  it("seeds panels with their own properties only", () => {
    const form = stacItemToForm(original());
    expect(form.extension_properties![EO]).toEqual({ "eo:cloud_cover": 20, "eo:gsd": 10 });
    expect(form.extension_properties![VIEW]).toEqual({ "view:off_nadir": 3 });
    expect(form.properties!.map((p) => p.key).sort()).toEqual(["title", "vendor:secret"]);
  });

  it("an extension-panel edit wins over the original value", () => {
    const saved = submit(original(), (f) => {
      f.extension_properties![EO] = { ...f.extension_properties![EO], "eo:cloud_cover": 55 };
    });
    expect(saved.properties["eo:cloud_cover"]).toBe(55);
    expect(saved.properties["eo:gsd"]).toBe(10);
  });

  it("a generic property edit wins", () => {
    const saved = submit(original(), (f) => {
      f.properties!.find((p) => p.key === "title")!.value = "Edited";
    });
    expect(saved.properties.title).toBe("Edited");
  });

  it("a property deleted in an extension panel stays deleted", () => {
    const saved = submit(original(), (f) => {
      const { "eo:gsd": _gsd, ...rest } = f.extension_properties![EO];
      f.extension_properties![EO] = rest;
    });
    expect(saved.properties).not.toHaveProperty("eo:gsd");
    expect(saved.properties["eo:cloud_cover"]).toBe(20);
  });

  it("a property deleted from the generic list stays deleted; hidden ones survive", () => {
    const saved = submit(original(), (f) => {
      f.properties = f.properties!.filter((p) => p.key !== "title");
    });
    expect(saved.properties).not.toHaveProperty("title");
    expect(saved.properties["vendor:secret"]).toEqual({ a: 1 });
    expect(saved.properties._internal).toBe("x");
  });

  it("a stored change by another writer survives an untouched field", () => {
    const item = original();
    const latest = original();
    latest.properties.title = "Changed elsewhere";
    latest.links.push({ rel: "derived_from", href: "https://example.com/other" });
    const parsed = itemFormSchema.parse(stacItemToForm(item));
    const saved = mergeItemEdit({
      loaded: loadedAsForm(item, "col"),
      edited: formToStacItem(parsed, "col", "1.0.0"),
      latest,
    });
    expect(saved.properties.title).toBe("Changed elsewhere");
    expect(saved.links).toHaveLength(2);
  });
});

describe("new item", () => {
  it("builds a UTC datetime from the (UTC) input and empty links", () => {
    const form: ItemFormData = {
      id: "n",
      datetime: "2024-01-15T12:34:56",
      geometry: null,
      properties: [],
      assets: [{ key: "d", asset: { href: "https://x/y", title: "", type: "" } }],
    };
    const item = formToStacItem(form, "col");
    expect(item.properties.datetime).toBe("2024-01-15T12:34:56Z");
    expect(item.links).toEqual([]);
    expect(item.assets.d).toEqual({ href: "https://x/y" });
  });
});

describe("datetime precision", () => {
  it.each([
    "2024-01-15T12:34:56.789Z",
    "2024-01-15T12:34:56.123456789Z",
    "2024-01-15T12:34:56.5+00:00",
  ])("an untouched %s is saved byte-for-byte", (stored) => {
    const item = original();
    item.properties.datetime = stored;
    const form = stacItemToForm(item);
    expect(form.datetime).toBe("2024-01-15T12:34:56");
    expect(submit(item).properties.datetime).toBe(stored);
  });

  it("the form schema accepts minutes, seconds and fractions", () => {
    const ok = (datetime: string) => itemFormSchema.safeParse({ ...stacItemToForm(original()), datetime }).success;
    expect(ok("2024-01-15T06:34")).toBe(true);
    expect(ok("2024-01-15T06:34:56")).toBe(true);
    expect(ok("2024-01-15T06:34:56.123456789")).toBe(true);
    expect(ok("garbage")).toBe(false);
  });
});

describe("extension prefix lookup", () => {
  it("uses the well-known table, the registry, then the URL", () => {
    expect(extensionPrefix("https://stac-extensions.github.io/projection/v1.1.0/schema.json")).toBe("proj");
    expect(extensionPrefix("https://stac-extensions.github.io/scientific/v1.0.0/schema.json")).toBe("sci");
    const url = "http://localhost:4321/api/extensions/abc-1/schema";
    expect(extensionPrefix(url)).toBeNull();
    expect(extensionPrefix(url, [{ id: "abc-1", prefix: "acme" }])).toBe("acme");
  });

  it("seeds a registered extension's panel once the registry is known", () => {
    const url = "http://localhost:4321/api/extensions/abc-1/schema";
    const item = original();
    item.stac_extensions = [url];
    item.properties["acme:level"] = 3;
    const form = stacItemToForm(item);
    expect(form.properties!.some((p) => p.key === "acme:level")).toBe(true);
    const next = reconcileExtensions({
      urls: [url],
      previous: [url],
      properties: form.properties!,
      extensionProperties: form.extension_properties!,
      registry: [{ id: "abc-1", prefix: "acme" }],
    });
    expect(next.extensionProperties[url]).toEqual({ "acme:level": 3 });
    expect(next.properties.some((p) => p.key === "acme:level")).toBe(false);
  });
});

describe("extension list changes", () => {
  const EO11 = "https://stac-extensions.github.io/eo/v1.1.0/schema.json";
  const apply = (item: StacItem, urls: string[]) => {
    const form = stacItemToForm(item);
    const next = reconcileExtensions({
      urls,
      previous: form.stac_extensions!,
      properties: form.properties!,
      extensionProperties: form.extension_properties!,
    });
    return { ...form, ...next, extension_properties: next.extensionProperties, stac_extensions: urls };
  };
  const save = (item: StacItem, form: ItemFormData) =>
    mergeItemEdit({
      loaded: loadedAsForm(item, "col"),
      edited: formToStacItem(itemFormSchema.parse(form), "col", "1.0.0"),
      latest: item,
    });

  it("swapping an extension version keeps its properties in the new panel", () => {
    const item = original();
    const form = apply(item, [EO11, VIEW]);
    expect(form.extension_properties[EO11]).toEqual({ "eo:cloud_cover": 20, "eo:gsd": 10 });
    const saved = save(item, form);
    expect(saved.stac_extensions).toEqual([EO11, VIEW]);
    expect(saved.properties["eo:cloud_cover"]).toBe(20);
  });

  it("removing an extension never deletes its properties (incl. ones outside its schema)", () => {
    const item = original();
    item.properties["eo:custom"] = "x";
    const form = apply(item, [VIEW]);
    expect(form.properties.map((p) => p.key)).toContain("eo:custom");
    const saved = save(item, form);
    expect(saved.stac_extensions).toEqual([VIEW]);
    expect(saved.properties["eo:custom"]).toBe("x");
    expect(saved.properties["eo:gsd"]).toBe(10);
  });

  it("a string value that looks like JSON survives moving to the generic list", () => {
    const item = original();
    item.properties["eo:code"] = "123";
    const saved = save(item, apply(item, [VIEW]));
    expect(saved.properties["eo:code"]).toBe("123");
  });

  it("keeps an extension another writer added meanwhile", () => {
    const item = original();
    const latest = original();
    latest.stac_extensions = [EO, VIEW, "https://stac-extensions.github.io/sat/v1.0.0/schema.json"];
    const form = apply(item, [EO]);
    const saved = mergeItemEdit({
      loaded: loadedAsForm(item, "col"),
      edited: formToStacItem(itemFormSchema.parse(form), "col", "1.0.0"),
      latest,
    });
    expect(saved.stac_extensions).toEqual([EO, "https://stac-extensions.github.io/sat/v1.0.0/schema.json"]);
  });
});

describe("extension panel output is filtered (live 500, #229)", () => {
  const AUTH = "https://stac-extensions.github.io/authentication/v1.1.0/schema.json";
  const stored = (): StacItem => {
    const item = original();
    item.stac_extensions = [EO, AUTH];
    item.properties = {
      datetime: "2024-01-15T12:34:56Z",
      title: "Original",
      mystery: "m",
      "eo:cloud_cover": 20,
      "eo:custom": "c",
    };
    return item;
  };
  // What the RJSF panels emitted in the browser: the whole schema envelope.
  const dirtyPanels = (f: ItemFormData) => {
    f.extension_properties![EO] = {
      ...f.extension_properties![EO],
      type: "Feature",
      stac_extensions: [],
      properties: { "auth:schemes": {} },
      "eo:bands": [{}],
    };
    f.extension_properties![AUTH] = { "auth:schemes": {}, id: "x", links: [] };
  };

  it("keeps only the properties an extension owns", () => {
    const saved = submit(stored(), (f) => {
      f.properties!.find((p) => p.key === "title")!.value = "Edited";
      dirtyPanels(f);
    });
    expect(saved.properties).toEqual({
      datetime: "2024-01-15T12:34:56Z",
      title: "Edited",
      mystery: "m",
      "eo:cloud_cover": 20,
      "eo:custom": "c",
    });
  });

  it("an edit to an owned extension property still saves", () => {
    const saved = submit(stored(), (f) => {
      dirtyPanels(f);
      f.extension_properties![EO]["eo:cloud_cover"] = 7;
    });
    expect(saved.properties["eo:cloud_cover"]).toBe(7);
    expect(saved.properties).not.toHaveProperty("properties");
  });

  it("never writes item-level keys, even for an extension with an unknown prefix", () => {
    const unknown = "https://example.com/custom.json";
    const item = stored();
    const built = formToStacItem(
      {
        ...itemFormSchema.parse(stacItemToForm(item)),
        stac_extensions: [unknown],
        extension_properties: {
          [unknown]: { type: "Feature", properties: {}, id: "x", geometry: null, "acme:level": 2 },
        },
      },
      "col",
    );
    expect(built.properties["acme:level"]).toBe(2);
    for (const bad of ["type", "properties", "id", "geometry", "stac_extensions"]) {
      expect(built.properties).not.toHaveProperty(bad);
    }
  });

  it("an empty default the user never typed is not added, a stored one stays", () => {
    const withBands = stored();
    withBands.properties["eo:bands"] = [];
    const saved = submit(stored(), dirtyPanels);
    expect(saved.properties).not.toHaveProperty("eo:bands");
    expect(submit(withBands, dirtyPanels).properties["eo:bands"]).toEqual([]);
  });
});

describe("removing an extension re-homes only real, owned values (#229 N3/N4)", () => {
  const reconcile = (panel: Record<string, unknown>, stored = {}) =>
    reconcileExtensions({
      urls: [VIEW],
      previous: [EO, VIEW],
      properties: [],
      extensionProperties: { [EO]: panel, [VIEW]: {} },
      stored,
    });

  it("drops envelope keys and blank defaults, keeps owned values", () => {
    const out = reconcile({
      type: "Feature",
      properties: { "auth:schemes": {} },
      stac_extensions: [],
      "eo:bands": [{}],
      "eo:cloud_cover": 5,
    });
    expect(out.properties).toEqual([{ key: "eo:cloud_cover", value: "5" }]);
  });

  it("creates no row for a cleared (undefined) value", () => {
    expect(reconcile({ "eo:cloud_cover": undefined }).properties).toEqual([]);
  });

  it("keeps a stored value even if blank", () => {
    expect(reconcile({ "eo:bands": [] }, { "eo:bands": [] }).properties).toEqual([
      { key: "eo:bands", value: "[]" },
    ]);
  });
});

describe("generic rows and create mode", () => {
  it("a generic row the user typed as [] is saved", () => {
    const saved = submit(original(), (f) => f.properties!.push({ key: "tags", value: "[]" }));
    expect(saved.properties.tags).toEqual([]);
  });

  it("create mode applies the same panel filter", () => {
    const built = formToStacItem(
      {
        id: "n",
        datetime: "2024-01-15T12:34",
        geometry: null,
        properties: [],
        stac_extensions: [EO],
        extension_properties: { [EO]: { "eo:bands": [{}], type: "Feature", "eo:cloud_cover": 3 } },
      },
      "col",
    );
    expect(built.properties).toEqual({ datetime: "2024-01-15T12:34:00Z", "eo:cloud_cover": 3 });
  });
});

describe("login-proxy additions are not saved (#259)", () => {
  const OIDC = {
    type: "openIdConnect",
    openIdConnectUrl: "http://localhost:8180/realms/r/.well-known/openid-configuration",
  };
  /** The stored item as the proxy returns it. */
  const read = (item: StacItem): StacItem => ({
    ...item,
    stac_extensions: [
      ...(item.stac_extensions ?? []).filter((u) => u !== PROXY_AUTH_EXTENSION),
      PROXY_AUTH_EXTENSION,
    ],
    properties: {
      ...item.properties,
      "auth:schemes": { ...(item.properties["auth:schemes"] as object), oidc: OIDC },
    },
  });
  /** The form opened on `shown`, saved onto the re-read `latest`. */
  const saveOnto = (shown: StacItem, latest: StacItem, edit: (f: ItemFormData) => void = () => {}) => {
    const form = stacItemToForm(shown);
    edit(form);
    const edited = formToStacItem(itemFormSchema.parse(form) as ItemFormData, "col", "1.0.0", {
      stored: shown.properties,
    });
    return mergeItemEdit({ loaded: loadedAsForm(shown, "col"), edited, latest });
  };

  it("an untouched save onto a decorated re-read stores none of it", () => {
    const stored = original();
    expect(saveOnto(stored, read(stored))).toEqual(stored);
  });

  it("an edit saves the edit and still no decoration", () => {
    const stored = original();
    const saved = saveOnto(stored, read(stored), (f) => {
      f.properties!.find((p) => p.key === "title")!.value = "Edited";
    });
    expect(saved).toEqual({ ...stored, properties: { ...stored.properties, title: "Edited" } });
  });

  it("an owner's own auth fields survive", () => {
    const mine = { basic: { type: "http", scheme: "basic" } };
    const stored = original();
    stored.stac_extensions = [...stored.stac_extensions!, PROXY_AUTH_EXTENSION];
    stored.properties = { ...stored.properties, "auth:schemes": mine };
    const saved = saveOnto(stored, read(stored));
    expect(saved).toEqual(stored);
  });
});
