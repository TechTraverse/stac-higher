/**
 * getCollections follows `rel: "next"` links (issue #230), staying inside the
 * catalog base, bounded, and flagging truncation.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

const BUILT_IN = "http://localhost:8081";
const EXTERNAL = {
  id: "user-1",
  name: "External API",
  url: "https://stac.example.com/api",
  isDefault: false,
  proxy: true,
};

async function importCollections() {
  vi.resetModules();
  const engine: Record<string, string> = {
    "stac-catalogs": JSON.stringify([EXTERNAL]),
  };
  const { setPersistentEngine } = await import("@nanostores/persistent");
  setPersistentEngine(engine, {
    addEventListener() {},
    removeEventListener() {},
  });
  await import("@/stores/catalogStore");
  return await import("@/lib/stac-api/collections");
}

function json(body: unknown) {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "content-type": "application/json" },
  });
}

const col = (i: number) => ({ id: `c${i}`, type: "Collection" });

/** A server of `total` collections paged by `size`, with next links on `base`. */
function pagedServer(
  base: string,
  total: number,
  size: number,
  nextBase = base,
) {
  return (url: string) => {
    const u = new URL(url);
    const offset = Number(u.searchParams.get("offset") ?? 0);
    const slice = Array.from(
      { length: Math.min(size, Math.max(0, total - offset)) },
      (_, i) => col(offset + i),
    );
    const links: unknown[] = [{ rel: "self", href: url }];
    if (offset + size < total) {
      links.push({
        rel: "next",
        method: "GET",
        href: `${nextBase}/collections?offset=${offset + size}`,
      });
    }
    return json({ collections: slice, links });
  };
}

let fetchMock: ReturnType<typeof vi.fn>;
function serve(handler: (url: string, init?: RequestInit) => Response) {
  fetchMock = vi.fn(async (url: string, init?: RequestInit) =>
    handler(url, init),
  );
  vi.stubGlobal("fetch", fetchMock);
}

beforeEach(() => {
  vi.unstubAllGlobals();
});
afterEach(() => {
  vi.unstubAllGlobals();
});

describe("getCollections paging", () => {
  it("returns all 25 collections over pages of 10", async () => {
    const { getCollections } = await importCollections();
    serve(pagedServer(BUILT_IN, 25, 10));
    const res = await getCollections();
    expect(res.collections.map((c) => c.id)).toEqual(
      Array.from({ length: 25 }, (_, i) => `c${i}`),
    );
    expect(res.truncated).toBeFalsy();
    expect(res.links.some((l) => l.rel === "next")).toBe(false);
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("does not follow a next link outside the catalog base", async () => {
    const { getCollections } = await importCollections();
    serve(pagedServer(BUILT_IN, 25, 10, "https://evil.example.org"));
    const res = await getCollections();
    expect(res.collections).toHaveLength(10);
    expect(res.truncated).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("does not follow a look-alike host that merely shares the base prefix", async () => {
    const { getCollections } = await importCollections();
    serve(pagedServer(BUILT_IN, 25, 10, "http://localhost:8081.evil.org"));
    const res = await getCollections();
    expect(res.collections).toHaveLength(10);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("stops on a non-GET next link", async () => {
    const { getCollections } = await importCollections();
    serve(() =>
      json({
        collections: [col(0)],
        links: [
          {
            rel: "next",
            method: "POST",
            href: `${BUILT_IN}/collections`,
            body: { token: "x" },
          },
        ],
      }),
    );
    const res = await getCollections();
    expect(res.collections).toHaveLength(1);
    expect(res.truncated).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("terminates on a repeated next link", async () => {
    const { getCollections } = await importCollections();
    serve(() =>
      json({
        collections: [col(0)],
        links: [{ rel: "next", href: `${BUILT_IN}/collections?offset=10` }],
      }),
    );
    const res = await getCollections();
    // page 1 (initial) + page 2 (offset=10); page 2 repeats offset=10 -> stop.
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(res.truncated).toBe(true);
  });

  it("marks the result truncated when the page cap is hit", async () => {
    const { getCollections, MAX_COLLECTION_PAGES } = await importCollections();
    serve((url) => {
      const n = Number(new URL(url).searchParams.get("offset") ?? 0);
      return json({
        collections: [col(n)],
        links: [{ rel: "next", href: `${BUILT_IN}/collections?offset=${n + 1}` }],
      });
    });
    const res = await getCollections();
    expect(fetchMock).toHaveBeenCalledTimes(MAX_COLLECTION_PAGES);
    expect(res.collections).toHaveLength(MAX_COLLECTION_PAGES);
    expect(res.truncated).toBe(true);
  });

  it("behaves as a single request when there is no next link", async () => {
    const { getCollections } = await importCollections();
    serve(() =>
      json({ collections: [col(0), col(1)], links: [{ rel: "self", href: "x" }] }),
    );
    const res = await getCollections();
    expect(res.collections).toHaveLength(2);
    expect(res.truncated).toBeFalsy();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("routes every page of an external catalog through the proxy", async () => {
    const { getCollections } = await importCollections();
    const handler = pagedServer(EXTERNAL.url, 25, 10);
    // The proxy wraps the real target in a header; answer by that target.
    fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      const target = (init?.headers as Record<string, string>)[
        "X-Proxy-Target"
      ];
      return handler(target);
    });
    vi.stubGlobal("fetch", fetchMock);
    const res = await getCollections(EXTERNAL.url);
    expect(res.collections).toHaveLength(25);
    expect(fetchMock).toHaveBeenCalledTimes(3);
    for (const [url, init] of fetchMock.mock.calls) {
      expect(url).toBe("/api/proxy");
      const h = (init as RequestInit).headers as Record<string, string>;
      expect(h["X-Proxy-Endpoint"]).toBe(EXTERNAL.url);
      expect(h["X-Proxy-Target"].startsWith(`${EXTERNAL.url}/collections`)).toBe(true);
    }
  });

  it("surfaces a login-required 401 on a later page instead of a truncated list", async () => {
    const { getCollections } = await importCollections();
    const handler = pagedServer(EXTERNAL.url, 25, 10);
    fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      const target = (init?.headers as Record<string, string>)["X-Proxy-Target"];
      if (target.includes("offset=")) {
        return new Response(JSON.stringify({ code: "unauthenticated" }), {
          status: 401,
          headers: { "X-Proxy-Login-Required": "1" },
        });
      }
      return handler(target);
    });
    vi.stubGlobal("fetch", fetchMock);
    await expect(getCollections(EXTERNAL.url)).rejects.toThrow(
      "Sign in to browse external catalogs",
    );
    expect(fetchMock).toHaveBeenCalledTimes(2); // first page + one failed page, no retry
  });

  it("treats a missing collections array as empty on every page", async () => {
    const { getCollections } = await importCollections();
    serve(() => json({ links: [] }));
    expect((await getCollections()).collections).toEqual([]);
    serve((url) =>
      url.includes("offset=")
        ? json({ links: [] })
        : json({
            collections: [col(0)],
            links: [{ rel: "next", href: `${BUILT_IN}/collections?offset=1` }],
          }),
    );
    const res = await getCollections();
    expect(res.collections).toHaveLength(1);
  });

  it("resolves a relative next href against the current page", async () => {
    const { getCollections } = await importCollections();
    serve((url) =>
      url.includes("offset=")
        ? json({ collections: [col(1)], links: [] })
        : json({
            collections: [col(0)],
            links: [{ rel: "next", href: "/collections?offset=1" }],
          }),
    );
    const res = await getCollections();
    expect(res.collections).toHaveLength(2);
    expect(res.truncated).toBeFalsy();
  });

  it("only follows exactly /collections, not sub-resources", async () => {
    const { getCollections } = await importCollections();
    serve(() =>
      json({
        collections: [col(0)],
        links: [{ rel: "next", href: `${BUILT_IN}/collections/c0/items` }],
      }),
    );
    const res = await getCollections();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(res.truncated).toBe(true);
  });

  it("keeps fetched pages and flags truncated when a later page fails", async () => {
    const { getCollections } = await importCollections();
    serve((url) =>
      url.includes("offset=")
        ? new Response("boom", { status: 500 })
        : json({
            collections: [col(0)],
            links: [{ rel: "next", href: `${BUILT_IN}/collections?offset=1` }],
          }),
    );
    const res = await getCollections();
    expect(res.collections).toHaveLength(1);
    expect(res.truncated).toBe(true);
  });

  it("still fails when the first page fails", async () => {
    const { getCollections } = await importCollections();
    serve(() => new Response("boom", { status: 500 }));
    await expect(getCollections()).rejects.toThrow();
  });

  it("passes the abort signal to every request and does not swallow aborts", async () => {
    const { getCollections } = await importCollections();
    const ctl = new AbortController();
    serve((url) =>
      json({
        collections: [col(0)],
        links: url.includes("offset=")
          ? []
          : [{ rel: "next", href: `${BUILT_IN}/collections?offset=1` }],
      }),
    );
    await getCollections(undefined, ctl.signal);
    for (const [, init] of fetchMock.mock.calls) {
      expect((init as RequestInit).signal).toBe(ctl.signal);
    }
    serve((url) => {
      if (url.includes("offset=")) {
        ctl.abort();
        throw new DOMException("aborted", "AbortError");
      }
      return json({
        collections: [col(0)],
        links: [{ rel: "next", href: `${BUILT_IN}/collections?offset=1` }],
      });
    });
    await expect(getCollections(undefined, ctl.signal)).rejects.toThrow();
  });

  it("retries a failed later page once and returns a complete list", async () => {
    const { getCollections } = await importCollections();
    let failed = false;
    serve((url) => {
      if (!url.includes("offset=")) {
        return json({
          collections: [col(0)],
          links: [{ rel: "next", href: `${BUILT_IN}/collections?offset=1` }],
        });
      }
      if (!failed) {
        failed = true;
        return new Response("boom", { status: 500 });
      }
      return json({ collections: [col(1)], links: [] });
    });
    const res = await getCollections();
    expect(res.collections).toHaveLength(2);
    expect(res.truncated).toBeFalsy();
  });

  it("returns partial + truncated (and warns) when the retry also fails", async () => {
    const { getCollections } = await importCollections();
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    serve((url) =>
      url.includes("offset=")
        ? new Response("boom", { status: 500 })
        : json({
            collections: [col(0)],
            links: [{ rel: "next", href: `${BUILT_IN}/collections?offset=1` }],
          }),
    );
    const res = await getCollections();
    expect(res.collections).toHaveLength(1);
    expect(res.truncated).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(3); // first + failed + retry
    expect(warn).toHaveBeenCalled();
    warn.mockRestore();
  });

  it("does not retry on abort", async () => {
    const { getCollections } = await importCollections();
    const ctl = new AbortController();
    serve((url) => {
      if (url.includes("offset=")) {
        ctl.abort();
        throw new DOMException("aborted", "AbortError");
      }
      return json({
        collections: [col(0)],
        links: [{ rel: "next", href: `${BUILT_IN}/collections?offset=1` }],
      });
    });
    await expect(getCollections(undefined, ctl.signal)).rejects.toThrow();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});
