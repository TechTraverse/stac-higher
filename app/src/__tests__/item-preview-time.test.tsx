// The item edit form's JSON preview shows what will be saved (#268): an
// untouched time is the exact stored string, not the datetime-local form
// value (which has no fraction and is always UTC `Z`).
import { describe, it, expect, vi, afterEach } from "vitest";

vi.mock("@/components/layout/AppShell", () => ({
  AppShell: ({ children }: { children: unknown }) => children,
}));
vi.mock("@/components/items/ItemGeometryEditor", () => ({ ItemGeometryEditor: () => null }));
vi.mock("@/components/extensions/ExtensionPicker", () => ({ ExtensionPicker: () => null }));
vi.mock("@/components/extensions/ExtensionFields", () => ({ ExtensionFields: () => null }));
vi.mock("@stac-higher/shared", async (orig) => ({
  ...(await orig<typeof import("@stac-higher/shared")>()),
  JsonViewer: ({ data }: { data: unknown }) => (
    <pre data-testid="preview">{JSON.stringify(data)}</pre>
  ),
}));
vi.mock("@/lib/map/bbox", () => ({ geometryToBbox: vi.fn(() => [0, 0, 1, 1]) }));
vi.mock("@nanostores/react", () => ({ useStore: vi.fn(() => ({ url: "http://localhost:8082" })) }));
vi.mock("@/stores/catalogStore", () => ({ $builtInCatalog: null }));
vi.mock("@/lib/query/items", () => ({
  useCreateItem: vi.fn(() => ({ mutate: vi.fn() })),
  useUpdateItem: vi.fn(() => ({ mutate: vi.fn() })),
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

import { render, screen, fireEvent } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ItemFormPage } from "@/components/items/ItemForm";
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
    links: [{ rel: "self", href: "http://x/i" }],
    assets: {},
    collection: "col",
  }) as unknown as StacItem;

function previewOf(it: StacItem) {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ItemFormPage collectionId="col" existingItem={it} />
    </QueryClientProvider>,
  );
  return JSON.parse(screen.getByTestId("preview").textContent ?? "null") as StacItem;
}

describe.each(["America/Denver", "Asia/Kolkata"])("item preview in %s", (tz) => {
  it.each([
    "2024-03-05T12:34:56.123456Z",
    "2024-03-05T12:34:56.123Z",
    "2024-03-05T12:34:56+02:00",
    "2024-03-05T12:34:56Z",
    "2024-03-05T12:34Z",
    "2024-03-10T02:30:00Z",
  ])("shows the stored string %s for an untouched time", (stored) => {
    process.env.TZ = tz;
    expect(previewOf(item(stored)).properties.datetime).toBe(stored);
  });

  it("shows the edited value, as UTC, once the user changes it", () => {
    process.env.TZ = tz;
    previewOf(item("2024-03-05T12:34:56.123456+02:00"));
    fireEvent.change(screen.getByLabelText("Datetime (UTC)"), {
      target: { value: "2024-03-06T01:00" },
    });
    expect(JSON.parse(screen.getByTestId("preview").textContent!).properties.datetime).toBe(
      "2024-03-06T01:00:00Z",
    );
  });
});
