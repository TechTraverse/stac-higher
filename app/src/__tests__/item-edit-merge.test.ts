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
  localInputToUtc,
  mergeItemEdit,
  utcToLocalInput,
} from "@/lib/stac-api/itemEdit";
import { itemFormSchema, type ItemFormData } from "@/lib/stac-api/schemas";
import type { StacItem } from "@/lib/stac-api/types";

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
  const edited = formToStacItem(parsed, "col", item.stac_version);
  return mergeItemEdit({ loaded: loadedAsForm(item, "col"), edited, latest: item });
}

describe("datetime-local conversion", () => {
  it("runs in a non-UTC zone", () => {
    expect(new Date("2024-01-15T12:00:00Z").getTimezoneOffset()).toBe(360);
  });

  it("is symmetric and keeps seconds", () => {
    const local = utcToLocalInput("2024-01-15T12:34:56Z");
    expect(local).toBe("2024-01-15T06:34:56");
    expect(localInputToUtc(local)).toBe("2024-01-15T12:34:56.000Z");
  });

  it("honours an injected offset, across a DST boundary", () => {
    expect(utcToLocalInput("2024-07-01T12:00:00Z", 300)).toBe("2024-07-01T07:00:00");
    expect(localInputToUtc("2024-07-01T07:00", 300)).toBe("2024-07-01T12:00:00.000Z");
    // Chicago: CDT (-5) in July, CST (-6) in January
    expect(utcToLocalInput("2024-07-01T12:00:00Z")).toBe("2024-07-01T07:00:00");
  });

  it("keeps milliseconds and rejects junk", () => {
    expect(utcToLocalInput("2024-01-15T12:00:00.250Z")).toBe("2024-01-15T06:00:00.250");
    expect(localInputToUtc("")).toBeNull();
    expect(localInputToUtc("nope")).toBeNull();
  });
});

describe("extensionPrefix", () => {
  it("reads the prefix from the conventional URL layout", () => {
    expect(extensionPrefix(EO)).toBe("eo");
    expect(extensionPrefix("https://x.org/projection/v2.0.0-beta.1/schema.json")).toBe("projection");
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
    expect(saved.properties.datetime).toBe("2024-01-10T14:00:00.000Z");
    expect(saved.properties.start_datetime).toBe("2024-01-01T00:00:00Z");
    expect(saved.properties.end_datetime).toBe("2024-01-31T00:00:00Z");
  });

  it("converts an edited local time to UTC", () => {
    const saved = submit(original(), (f) => (f.datetime = "2024-01-15T09:00:00"));
    expect(saved.properties.datetime).toBe("2024-01-15T15:00:00.000Z");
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
  it("builds a UTC datetime from the local input and empty links", () => {
    const form: ItemFormData = {
      id: "n",
      datetime: "2024-01-15T06:34:56",
      geometry: null,
      properties: [],
      assets: [{ key: "d", asset: { href: "https://x/y", title: "", type: "" } }],
    };
    const item = formToStacItem(form, "col");
    expect(item.properties.datetime).toBe("2024-01-15T12:34:56.000Z");
    expect(item.links).toEqual([]);
    expect(item.assets.d).toEqual({ href: "https://x/y" });
  });
});
