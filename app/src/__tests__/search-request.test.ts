/**
 * Request shapes for item search (#231): a text filter must ride a GET with
 * `filter-lang=cql2-text` (a POST body only accepts cql2-json), and paging
 * follows the response's `rel="next"` link, GET or POST.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";

const stacFetch = vi.fn();
vi.mock("@/lib/stac-api/client", () => ({
  stacFetch: (...a: unknown[]) => stacFetch(...a),
}));

import {
  searchItems,
  searchNextPage,
  usableNextLink,
  MAX_SEARCH_URL_LENGTH,
} from "@/lib/stac-api/search";

const BASE = "http://cat.example/stac";

beforeEach(() => {
  stacFetch.mockReset();
  stacFetch.mockResolvedValue({ type: "FeatureCollection", features: [], links: [] });
});

describe("searchItems", () => {
  it("sends a text filter as GET with filter-lang=cql2-text and the other params", async () => {
    await searchItems(
      {
        limit: 50,
        collections: ["a", "b"],
        bbox: [1, 2, 3, 4],
        datetime: "2020-01-01T00:00:00.000Z/..",
        filter: "eo:cloud_cover < 20" as unknown as Record<string, unknown>,
        "filter-lang": "cql2-text",
      },
      BASE,
    );
    const [path, opts] = stacFetch.mock.calls[0];
    expect(opts.method ?? "GET").toBe("GET");
    expect(opts.body).toBeUndefined();
    expect(opts.endpointUrl).toBe(BASE);
    const url = new URL(path, "http://x");
    expect(url.pathname).toBe("/search");
    expect(url.searchParams.get("filter")).toBe("eo:cloud_cover < 20");
    expect(url.searchParams.get("filter-lang")).toBe("cql2-text");
    expect(url.searchParams.get("collections")).toBe("a,b");
    expect(url.searchParams.get("bbox")).toBe("1,2,3,4");
    expect(url.searchParams.get("datetime")).toBe("2020-01-01T00:00:00.000Z/..");
    expect(url.searchParams.get("limit")).toBe("50");
  });

  it("keeps a plain search and a JSON filter as POST bodies", async () => {
    const body = { limit: 50, filter: { op: "<", args: [{ property: "x" }, 1] }, "filter-lang": "cql2-json" };
    await searchItems(body, BASE);
    expect(stacFetch).toHaveBeenCalledWith("/search", {
      method: "POST",
      body,
      endpointUrl: BASE,
      signal: undefined,
    });
  });

  it("refuses a text filter combined with intersects instead of dropping the geometry", async () => {
    await expect(
      searchItems(
        {
          intersects: { type: "Point", coordinates: [0, 0] },
          filter: "a = 1" as unknown as Record<string, unknown>,
          "filter-lang": "cql2-text",
        },
        BASE,
      ),
    ).rejects.toThrow(/intersects/);
    expect(stacFetch).not.toHaveBeenCalled();
  });

  it("refuses a text filter too long for a GET URL", async () => {
    await expect(
      searchItems(
        {
          filter: "a".repeat(MAX_SEARCH_URL_LENGTH) as unknown as Record<string, unknown>,
          "filter-lang": "cql2-text",
        },
        BASE,
      ),
    ).rejects.toThrow(/too long/);
    expect(stacFetch).not.toHaveBeenCalled();
  });
});

describe("usableNextLink / searchNextPage", () => {
  it("finds a same-catalog GET next link", () => {
    const link = { rel: "next", href: `${BASE}/search?token=n:2&limit=50` };
    expect(usableNextLink({ links: [{ rel: "self", href: "x" }, link] }, BASE)).toBe(link);
  });

  it("ignores links outside the catalog, to other paths, or absent", () => {
    expect(usableNextLink({ links: [] }, BASE)).toBeUndefined();
    expect(usableNextLink({ links: [{ rel: "next", href: "http://evil.example/stac/search?t=1" }] }, BASE)).toBeUndefined();
    expect(usableNextLink({ links: [{ rel: "next", href: `${BASE}/collections?t=1` }] }, BASE)).toBeUndefined();
    expect(usableNextLink({ links: [{ rel: "next", href: `${BASE}/items`, method: "POST", body: {} }] }, BASE)).toBeUndefined();
  });

  it("follows a GET next link by its href, relative to the catalog", async () => {
    await searchNextPage({ rel: "next", href: `${BASE}/search?token=next:abc&limit=50` }, { limit: 50 }, BASE);
    expect(stacFetch).toHaveBeenCalledWith("/search?token=next:abc&limit=50", {
      endpointUrl: BASE,
      signal: undefined,
    });
  });

  it("follows a relative GET next link", async () => {
    await searchNextPage({ rel: "next", href: "search?token=2" }, {}, BASE);
    expect(stacFetch.mock.calls[0][0]).toBe("/search?token=2");
  });

  it("POSTs a next link's body, merged over the original body when merge is true", async () => {
    await searchNextPage(
      { rel: "next", href: `${BASE}/search`, method: "POST", body: { token: "t2" }, merge: true },
      { limit: 50, collections: ["a"] },
      BASE,
    );
    expect(stacFetch).toHaveBeenCalledWith("/search", {
      method: "POST",
      body: { limit: 50, collections: ["a"], token: "t2" },
      endpointUrl: BASE,
      signal: undefined,
    });
  });

  it("POSTs only the link's body when merge is not set", async () => {
    await searchNextPage(
      { rel: "next", href: `${BASE}/search`, method: "POST", body: { token: "t2" } },
      { limit: 50 },
      BASE,
    );
    expect(stacFetch.mock.calls[0][1].body).toEqual({ token: "t2" });
  });

  it("re-sends the original body for a POST next link without a body", async () => {
    await searchNextPage({ rel: "next", href: `${BASE}/search?token=2`, method: "POST" }, { limit: 5 }, BASE);
    expect(stacFetch).toHaveBeenCalledWith("/search?token=2", {
      method: "POST",
      body: { limit: 5 },
      endpointUrl: BASE,
      signal: undefined,
    });
  });
});
