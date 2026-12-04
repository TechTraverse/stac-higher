// Both edit forms take UTC and show the same instant in the browser's local
// time beneath it (#263). TZ is varied per test (Node re-reads it on assignment).
import { describe, it, expect, vi, afterEach } from "vitest";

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

import { render, screen } from "@testing-library/react";
import { datetimeLocalToRfc3339, formatLocalReading } from "@/lib/datetime-local";
import { LocalTimeHint } from "@/components/shared/LocalTimeHint";
import { formToStacItem, loadedAsForm, stacItemToForm } from "@/components/items/ItemForm";
import { mergeItemEdit } from "@/lib/stac-api/itemEdit";
import { itemFormSchema } from "@/lib/stac-api/schemas";
import type { StacItem } from "@/lib/stac-api/types";

const originalTz = process.env.TZ;
afterEach(() => {
  if (originalTz === undefined) delete process.env.TZ;
  else process.env.TZ = originalTz;
});

const item = (datetime: string): StacItem =>
  ({
    type: "Feature",
    stac_version: "1.0.0",
    id: "i",
    geometry: { type: "Point", coordinates: [1, 2] },
    bbox: [1, 2, 1, 2],
    properties: { datetime, title: "T" },
    links: [],
    assets: {},
    collection: "col",
  }) as unknown as StacItem;

function save(it: StacItem, edit: (f: ReturnType<typeof stacItemToForm>) => void = () => {}) {
  const form = stacItemToForm(it);
  edit(form);
  const edited = formToStacItem(itemFormSchema.parse(form), "col", it.stac_version, {
    stored: it.properties,
  });
  return mergeItemEdit({ loaded: loadedAsForm(it, "col"), edited, latest: it });
}

describe("formatLocalReading", () => {
  it("reads a UTC input value in the given zone, with the zone name", () => {
    expect(formatLocalReading("2024-03-05T12:34:56", "America/Denver")).toBe("5 Mar 2024, 05:34:56 MST");
    expect(formatLocalReading("2024-03-05T12:34", "Europe/Paris")).toBe("5 Mar 2024, 13:34:00 GMT+1");
  });

  it("is empty for empty or unparseable input", () => {
    expect(formatLocalReading("")).toBeNull();
    expect(formatLocalReading(undefined)).toBeNull();
    expect(formatLocalReading("2024-03-05")).toBeNull();
    expect(formatLocalReading("nope")).toBeNull();
  });

  it("follows the daylight-saving change (US spring forward, 2024-03-10)", () => {
    // 07:59:59 UTC is 01:59:59 CST; one second later the clocks jump to 03:00 CDT.
    expect(formatLocalReading("2024-03-10T07:59:59", "America/Chicago")).toBe("10 Mar 2024, 01:59:59 CST");
    expect(formatLocalReading("2024-03-10T08:00:00", "America/Chicago")).toBe("10 Mar 2024, 03:00:00 CDT");
  });

  it("defaults to the browser zone", () => {
    process.env.TZ = "Asia/Kolkata";
    expect(formatLocalReading("2024-01-01T00:00")).toMatch(/^1 Jan 2024, 05:30:00 /);
    process.env.TZ = "America/Los_Angeles";
    expect(formatLocalReading("2024-01-01T00:00")).toBe("31 Dec 2023, 16:00:00 PST");
  });
});

describe("datetimeLocalToRfc3339 strictness and zero fractions", () => {
  it("rejects values Date.parse would roll over", () => {
    for (const v of ["2024-13-01T00:00", "2024-02-30T10:00", "2023-02-29T00:00", "2024-01-15T25:00", "2024-01-15T24:00", "2024-01-15T10:60", "2024-01-15T10:00:60"]) {
      expect(datetimeLocalToRfc3339(v), v).toBeNull();
    }
    expect(datetimeLocalToRfc3339("2024-02-29T23:59:59")).toBe("2024-02-29T23:59:59Z");
  });
  it("accepts years below 0100 (open-start sentinels)", () => {
    expect(datetimeLocalToRfc3339("0001-01-01T00:00")).toBe("0001-01-01T00:00:00Z");
    expect(datetimeLocalToRfc3339("0099-12-31T23:59")).toBe("0099-12-31T23:59:00Z");
    expect(datetimeLocalToRfc3339("0000-01-01T00:00")).toBe("0000-01-01T00:00:00Z");
    expect(datetimeLocalToRfc3339("0099-02-30T00:00")).toBeNull();
    const stored = "0001-01-01T00:00:00Z";
    const base = stacItemToForm(item(stored));
    expect(itemFormSchema.safeParse(base).success).toBe(true);
  });
  it("treats an all-zero fraction as none", () => {
    expect(datetimeLocalToRfc3339("2024-01-15T12:34:56.000")).toBe("2024-01-15T12:34:56Z");
    expect(datetimeLocalToRfc3339("2024-01-15T12:34:56.500")).toBe("2024-01-15T12:34:56.500Z");
  });
  it("the item schema rejects an unparseable datetime", () => {
    const base = stacItemToForm(item("2024-01-15T12:34:56Z"));
    expect(itemFormSchema.safeParse({ ...base, datetime: "2024-13-01T00:00" }).success).toBe(false);
    expect(itemFormSchema.safeParse({ ...base, datetime: "2024-02-30T00:00" }).success).toBe(false);
  });
  it("a changed then restored time keeps a stored fraction (.000 form)", () => {
    const stored = "2024-01-15T12:34:56.500000Z";
    const it = item(stored);
    const form = stacItemToForm(it);
    expect(form.datetime).toBe("2024-01-15T12:34:56");
    const saved = save(it, (f) => (f.datetime = "2024-01-15T12:34:56.000"));
    expect(saved.properties.datetime).toBe(stored);
  });
});

describe("LocalTimeHint", () => {
  it("shows the local line, and nothing for an empty value", () => {
    process.env.TZ = "America/Denver";
    const { rerender } = render(<LocalTimeHint value="2024-03-05T12:34:56" />);
    expect(screen.getByTestId("local-time-hint").textContent).toBe("Local: 5 Mar 2024, 05:34:56 MST");
    rerender(<LocalTimeHint value="" />);
    expect(screen.getByTestId("local-time-hint").textContent).toBe("");
    rerender(<LocalTimeHint value="2024-03-05T12:3" />);
    expect(screen.getByTestId("local-time-hint").textContent).toBe("");
  });
});

describe.each(["America/Chicago", "Asia/Kolkata", "Pacific/Auckland"])(
  "item form saves a stored time unchanged (TZ %s)",
  (tz) => {
    it.each([
      "2024-03-10T08:00:00Z", // the instant the Chicago clocks jump forward
      "2024-11-03T07:30:00Z", // the fall-back hour in Chicago
      "2024-01-15T12:34:56.789Z",
      "2024-01-15T12:34:56.123456789Z",
      "2024-01-15T14:34:56+02:00",
      "2024-01-15T12:34:56.5+00:00",
    ])("an untouched %s is written back byte-for-byte", (stored) => {
      process.env.TZ = tz;
      expect(save(item(stored)).properties.datetime).toBe(stored);
    });

    it("shows the UTC reading, whatever the zone", () => {
      process.env.TZ = tz;
      expect(stacItemToForm(item("2024-01-15T14:34:56+02:00")).datetime).toBe("2024-01-15T12:34:56");
    });

    it("an edited value is read as UTC, not shifted by the zone", () => {
      process.env.TZ = tz;
      const saved = save(item("2024-01-15T12:34:56Z"), (f) => (f.datetime = "2024-03-10T08:00:00"));
      expect(saved.properties.datetime).toBe("2024-03-10T08:00:00Z");
    });
  },
);
