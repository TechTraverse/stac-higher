/**
 * The search range follows the edit forms' convention (#268): the inputs take
 * UTC, show the local reading beneath, and the STAC `datetime` interval is
 * exact RFC 3339 UTC whatever the browser's zone.
 */
import { describe, it, expect, vi, beforeEach, afterEach, beforeAll } from "vitest";
import { render, screen, waitFor, fireEvent } from "@testing-library/react";

const { searchItems } = vi.hoisted(() => ({ searchItems: vi.fn() }));

vi.mock("@/stores/catalogStore", async () => {
  const { atom } = await import("nanostores");
  return {
    BUILT_IN_CATALOG_ID: "built-in",
    $catalogs: atom([
      { id: "built-in", name: "Built-in", url: "http://one.example", isDefault: true, builtIn: true },
    ]),
    $builtInCatalog: atom(null),
  };
});
vi.mock("@/components/layout/AppShell", async () => {
  const { QueryProvider } = await import("@/components/layout/QueryProvider");
  return {
    AppShell: ({ children }: { children: React.ReactNode }) => (
      <QueryProvider>{children}</QueryProvider>
    ),
  };
});
vi.mock("@/components/catalogs/CatalogSelector", () => ({ CatalogSelector: () => null }));
vi.mock("@/lib/query/collections", () => ({
  useCollections: () => ({ data: { collections: [] } }),
}));
vi.mock("@/lib/stac-api/search", async (orig) => ({
  ...(await orig<typeof import("@/lib/stac-api/search")>()),
  searchItems: (...a: unknown[]) => searchItems(...a),
  searchNextPage: vi.fn(),
  getLandingPage: vi.fn(),
}));
vi.mock("@stac-higher/shared", async (orig) => ({
  ...(await orig<typeof import("@stac-higher/shared")>()),
  StacMap: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  FootprintLayer: () => null,
  ItemCard: () => null,
}));

import { SearchPageComponent } from "@/components/search/SearchPage";
import { queryClient } from "@/lib/query/client";

const originalTz = process.env.TZ;
afterEach(() => {
  if (originalTz === undefined) delete process.env.TZ;
  else process.env.TZ = originalTz;
});

beforeAll(() => {
  window.matchMedia =
    window.matchMedia ||
    ((() => ({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    })) as unknown as typeof window.matchMedia);
});

beforeEach(() => {
  queryClient.clear(); // same params in two tests must hit the client again
  searchItems.mockReset();
  searchItems.mockResolvedValue({ type: "FeatureCollection", features: [], links: [] });
});

async function searchWith(start: string, end: string) {
  render(<SearchPageComponent />);
  if (start) fireEvent.change(screen.getByLabelText("Start (UTC)"), { target: { value: start } });
  if (end) fireEvent.change(screen.getByLabelText("End (UTC)"), { target: { value: end } });
  fireEvent.click(screen.getByRole("button", { name: /^Search$/ }));
  await waitFor(() => expect(searchItems).toHaveBeenCalled());
  return searchItems.mock.calls[0][0] as { datetime?: string };
}

describe.each(["America/Denver", "Asia/Kolkata", "Europe/Paris"])("search range in %s", (tz) => {
  it("sends the typed UTC values unshifted", async () => {
    process.env.TZ = tz;
    const p = await searchWith("2024-03-05T12:34", "2024-03-06T00:00");
    expect(p.datetime).toBe("2024-03-05T12:34:00Z/2024-03-06T00:00:00Z");
  });

  it("handles open-ended ranges", async () => {
    process.env.TZ = tz;
    expect((await searchWith("2024-03-05T12:34", "")).datetime).toBe("2024-03-05T12:34:00Z/..");
  });

  it("keeps seconds and fractions, and a time that does not exist locally", async () => {
    process.env.TZ = tz;
    // 02:30 on the US spring-forward day is skipped in Denver; UTC has no gap.
    const p = await searchWith("2024-03-10T02:30:15.250", "2024-11-03T01:30");
    expect(p.datetime).toBe("2024-03-10T02:30:15.250Z/2024-11-03T01:30:00Z");
  });
});

describe("search range inputs", () => {
  it("only end", async () => {
    expect((await searchWith("", "2024-03-06T00:00")).datetime).toBe("../2024-03-06T00:00:00Z");
  });

  it("sends no datetime when both are empty", async () => {
    expect((await searchWith("", "")).datetime).toBeUndefined();
  });

  it("shows the local reading beneath each input", () => {
    process.env.TZ = "America/Denver";
    render(<SearchPageComponent />);
    fireEvent.change(screen.getByLabelText("Start (UTC)"), {
      target: { value: "2024-03-05T12:34" },
    });
    const hints = screen.getAllByTestId("local-time-hint");
    expect(hints).toHaveLength(2);
    expect(hints[0].textContent).toBe("Local: 5 Mar 2024, 05:34:00 MST");
    expect(hints[1].textContent).toBe("");
  });
});
