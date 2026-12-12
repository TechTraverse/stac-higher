/**
 * /search island (#231): text filter request shape, catalog switch reset and
 * next-page loading. The STAC client and the map are mocked; the real
 * query hook and page logic run.
 */
import { describe, it, expect, vi, beforeEach, beforeAll } from "vitest";
import { render, screen, waitFor, fireEvent } from "@testing-library/react";

const { searchItems, searchNextPage, useCollections } = vi.hoisted(() => ({
  searchItems: vi.fn(),
  searchNextPage: vi.fn(),
  useCollections: vi.fn(),
}));

vi.mock("@/stores/catalogStore", async () => {
  const { atom } = await import("nanostores");
  return {
    BUILT_IN_CATALOG_ID: "built-in",
    $catalogs: atom([
      { id: "built-in", name: "Built-in", url: "http://one.example", isDefault: true, builtIn: true },
      { id: "other", name: "Other", url: "http://two.example", isDefault: false },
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
vi.mock("@/components/catalogs/CatalogSelector", () => ({
  CatalogSelector: ({ onChange }: { onChange: (id: string) => void }) => (
    <button onClick={() => onChange("other")}>switch-catalog</button>
  ),
}));
vi.mock("@/lib/query/collections", () => ({
  useCollections: (url: string) => useCollections(url),
}));
vi.mock("@/lib/stac-api/search", async (orig) => ({
  ...(await orig<typeof import("@/lib/stac-api/search")>()),
  searchItems: (...a: unknown[]) => searchItems(...a),
  searchNextPage: (...a: unknown[]) => searchNextPage(...a),
  getLandingPage: vi.fn(),
}));
vi.mock("@stac-higher/shared", async (orig) => ({
  ...(await orig<typeof import("@stac-higher/shared")>()),
  StacMap: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  FootprintLayer: ({ items }: { items: unknown[] }) => (
    <div data-testid="footprints">{items.length}</div>
  ),
  ItemCard: ({ item }: { item: { id: string } }) => (
    <div data-testid="item">{item.id}</div>
  ),
}));

import { StacApiError } from "@stac-higher/shared";
import { SearchPageComponent } from "@/components/search/SearchPage";

const feature = (id: string) => ({
  type: "Feature",
  id,
  collection: "c1",
  geometry: null,
  properties: {},
  links: [],
  assets: {},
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
  searchItems.mockReset();
  searchNextPage.mockReset();
  useCollections.mockReset();
  useCollections.mockImplementation((url: string) => ({
    data: {
      collections: [{ id: url.includes("two") ? "c-two" : "c-one", title: url.includes("two") ? "Two" : "One" }],
    },
  }));
});

describe("SearchPage", () => {
  it("passes a CQL2 text filter to the search client as text", async () => {
    searchItems.mockResolvedValue({ type: "FeatureCollection", features: [], links: [] });
    render(<SearchPageComponent />);
    const boxes = screen.getAllByRole("checkbox");
    fireEvent.click(boxes[1]); // CQL2 "Enable" (bbox is first)
    fireEvent.change(screen.getByPlaceholderText(/eo:cloud_cover/), {
      target: { value: "eo:cloud_cover < 20" },
    });
    fireEvent.click(screen.getByRole("button", { name: /^Search$/ }));
    await waitFor(() => expect(searchItems).toHaveBeenCalled());
    const [params, endpoint] = searchItems.mock.calls[0];
    expect(endpoint).toBe("http://one.example");
    expect(params.filter).toBe("eo:cloud_cover < 20");
    expect(params["filter-lang"]).toBe("cql2-text");
  });

  it("clears the selected collections and the last results when the catalog changes", async () => {
    searchItems.mockResolvedValue({
      type: "FeatureCollection",
      features: [feature("a")],
      links: [],
    });
    render(<SearchPageComponent />);
    fireEvent.click(screen.getByText("One"));
    fireEvent.click(screen.getByRole("button", { name: /^Search$/ }));
    await waitFor(() => expect(screen.getAllByTestId("item")).toHaveLength(1));
    expect(searchItems.mock.calls[0][0].collections).toEqual(["c-one"]);

    fireEvent.click(screen.getByText("switch-catalog"));
    await waitFor(() => expect(screen.queryAllByTestId("item")).toHaveLength(0));
    // The old query did not re-run against the new catalog.
    expect(searchItems).toHaveBeenCalledTimes(1);

    // The new catalog starts with nothing selected.
    fireEvent.click(screen.getByRole("button", { name: /^Search$/ }));
    await waitFor(() => expect(searchItems).toHaveBeenCalledTimes(2));
    const [params, endpoint] = searchItems.mock.calls[1];
    expect(endpoint).toBe("http://two.example");
    expect(params.collections).toBeUndefined();
  });

  it("loads the next page via the next link, appends it and covers it on the map", async () => {
    const next = { rel: "next", href: "http://one.example/search?token=2" };
    searchItems.mockResolvedValue({
      type: "FeatureCollection",
      features: [feature("a"), feature("b")],
      links: [next],
      numberMatched: 3,
    });
    searchNextPage.mockResolvedValue({
      type: "FeatureCollection",
      features: [feature("c")],
      links: [],
      numberMatched: 3,
    });
    render(<SearchPageComponent />);
    fireEvent.click(screen.getByRole("button", { name: /^Search$/ }));
    await waitFor(() => expect(screen.getAllByTestId("item")).toHaveLength(2));
    expect(screen.getByText(/2 of 3 loaded/)).toBeTruthy();
    expect(screen.getByTestId("footprints").textContent).toBe("2");

    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await waitFor(() => expect(screen.getAllByTestId("item")).toHaveLength(3));
    expect(searchNextPage.mock.calls[0][0]).toEqual(next);
    expect(searchNextPage.mock.calls[0][2]).toBe("http://one.example");
    expect(screen.getByTestId("footprints").textContent).toBe("3");
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("shows a filter the catalog rejects as a sentence and sends it once (#312)", async () => {
    searchItems.mockRejectedValue(
      new StacApiError(
        "STAC API error: 500 Internal Server Error",
        500,
        "argument of AND must be type boolean, not type text",
        "DatatypeMismatchError",
      ),
    );
    render(<SearchPageComponent />);
    fireEvent.click(screen.getAllByRole("checkbox")[1]); // CQL2 "Enable" (bbox is first)
    fireEvent.change(screen.getByPlaceholderText(/eo:cloud_cover/), {
      target: { value: "id LIKE" },
    });
    fireEvent.click(screen.getByRole("button", { name: /^Search$/ }));
    // The error panel only appears after the last attempt fails, so with a
    // retry this either times out (1 s retry delay) or sees two calls.
    expect(
      await screen.findByText(
        "The catalog could not run this filter: argument of AND must be type boolean, not type text.",
      ),
    ).toBeTruthy();
    expect(searchItems).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/STAC API error/)).toBeNull();
  });
});
