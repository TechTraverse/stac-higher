import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { ALL } from "@/pages/api/proxy";

const registry = vi.hoisted(() => ({ urls: [] as string[], fail: false }));
vi.mock("@/lib/proxy/storage", () => ({
  registeredCatalogUrls: vi.fn(async () => {
    if (registry.fail) throw new Error("db down");
    return registry.urls;
  }),
}));

const SIGNED_IN = {
  authenticated: true,
  mode: "oidc",
  identity: { sub: "u", roles: ["member"], groups: [] },
};
const BYPASS = {
  authenticated: true,
  mode: "bypass",
  identity: { sub: "dev", roles: ["operator"], groups: [] },
};
const ANONYMOUS = { authenticated: false, mode: "oidc", identity: null };

const mockFetch = vi.fn();
vi.stubGlobal("fetch", mockFetch);

beforeEach(() => {
  mockFetch.mockReset();
  registry.urls = ["http://example.com", "http://127.0.0.1:9999"];
  registry.fail = false;
  vi.stubEnv("SAFE_FETCH_ALLOW_HOSTS", "example.com");
});

afterEach(() => {
  vi.unstubAllEnvs();
});

function makeRequest(
  headers: Record<string, string> = {},
  options: { method?: string; body?: string } = {},
): Request {
  return new Request("http://localhost:4321/api/proxy", {
    method: options.method ?? "GET",
    headers,
    body: options.body,
  });
}

function makeContext(request: Request, auth: unknown = SIGNED_IN) {
  return { request, locals: { auth } } as unknown as Parameters<typeof ALL>[0];
}

describe("proxy API route: login required (#212)", () => {
  const headers = {
    "X-Proxy-Target": "http://example.com/collections",
  };

  it("returns 401 for an anonymous caller and fetches nothing", async () => {
    const res = await ALL(makeContext(makeRequest(headers), ANONYMOUS));
    expect(res.status).toBe(401);
    expect((await res.json()).code).toBe("unauthenticated");
    expect(mockFetch).not.toHaveBeenCalled();
  });

  it("marks its own 401 with X-Proxy-Login-Required", async () => {
    const res = await ALL(makeContext(makeRequest(headers), ANONYMOUS));
    expect(res.headers.get("X-Proxy-Login-Required")).toBe("1");
  });

  it("never forwards the caller's Authorization or Cookie upstream", async () => {
    mockFetch.mockResolvedValue(new Response("{}", { status: 200 }));
    const req = makeRequest({
      ...headers,
      Authorization: "Bearer app-jwt",
      Cookie: "session=abc",
      Accept: "application/json",
    });
    // bearer-authenticated caller (oidc, locals.bearerToken set)
    await ALL({
      request: req,
      locals: { auth: SIGNED_IN, bearerToken: "app-jwt" },
    } as never);
    // session caller
    await ALL(makeContext(req, SIGNED_IN));
    expect(mockFetch).toHaveBeenCalledTimes(2);
    for (const [, init] of mockFetch.mock.calls) {
      const h = new Headers((init as RequestInit).headers);
      expect(h.get("authorization")).toBeNull();
      expect(h.get("cookie")).toBeNull();
      expect(h.get("accept")).toBe("application/json");
    }
  });

  it("returns 401 when locals.auth is missing", async () => {
    const res = await ALL({ request: makeRequest(headers), locals: {} } as never);
    expect(res.status).toBe(401);
    expect(mockFetch).not.toHaveBeenCalled();
  });

  it("answers 401 before validating headers", async () => {
    const res = await ALL(makeContext(makeRequest({}), ANONYMOUS));
    expect(res.status).toBe(401);
  });

  it("forwards for a signed-in caller", async () => {
    mockFetch.mockResolvedValue(new Response("{}", { status: 200 }));
    const res = await ALL(makeContext(makeRequest(headers), SIGNED_IN));
    expect(res.status).toBe(200);
    expect(mockFetch).toHaveBeenCalled();
  });

  it("forwards in dev-bypass mode (static authenticated identity)", async () => {
    mockFetch.mockResolvedValue(new Response("{}", { status: 200 }));
    const res = await ALL(makeContext(makeRequest(headers), BYPASS));
    expect(res.status).toBe(200);
  });
});

describe("proxy API route", () => {
  it("returns 400 when X-Proxy-Target header is missing", async () => {
    const req = makeRequest({});
    const res = await ALL(makeContext(req));
    expect(res.status).toBe(400);
    const body = await res.json();
    expect(body.error).toMatch(/Missing X-Proxy-Target/);
  });

  it("returns 400 for invalid target URL", async () => {
    const req = makeRequest({
      "X-Proxy-Target": "not-a-url",
    });
    const res = await ALL(makeContext(req));
    expect(res.status).toBe(400);
    const body = await res.json();
    expect(body.error).toMatch(/Invalid target URL/);
  });

  it("returns 403 for non-http scheme", async () => {
    const req = makeRequest({
      "X-Proxy-Target": "ftp://example.com/collections",
    });
    const res = await ALL(makeContext(req));
    expect(res.status).toBe(403);
    const body = await res.json();
    expect(body.error).toMatch(/http or https/);
  });

  it("returns 403 when the target is not a registered catalog", async () => {
    const req = makeRequest({
      "X-Proxy-Target": "http://evil.com/collections",
    });
    const res = await ALL(makeContext(req));
    expect(res.status).toBe(403);
    const body = await res.json();
    expect(body.code).toBe("proxy_target_not_registered");
    expect(mockFetch).not.toHaveBeenCalled();
  });

  it("forwards GET request to target URL", async () => {
    mockFetch.mockResolvedValue(
      new Response(JSON.stringify({ collections: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );

    const req = makeRequest({
      "X-Proxy-Target": "http://example.com/collections",
      Accept: "application/json",
    });
    const res = await ALL(makeContext(req));

    expect(mockFetch).toHaveBeenCalledOnce();
    const [getUrl, getOpts] = mockFetch.mock.calls[0];
    expect(getUrl).toBe("http://example.com/collections");
    expect(getOpts.method).toBe("GET");
    expect(getOpts.headers).toEqual({ accept: "application/json" });
    expect(getOpts.body).toBeUndefined();
    expect(res.status).toBe(200);
    const body = await res.json();
    expect(body).toEqual({ collections: [] });
  });

  it("forwards POST request with body", async () => {
    mockFetch.mockResolvedValue(
      new Response(JSON.stringify({ id: "test" }), {
        status: 201,
        headers: { "Content-Type": "application/json" },
      }),
    );

    const postBody = JSON.stringify({ id: "test-collection" });
    const req = makeRequest(
      {
        "X-Proxy-Target": "http://example.com/collections",
        "Content-Type": "application/json",
      },
      { method: "POST", body: postBody },
    );
    const res = await ALL(makeContext(req));

    expect(mockFetch).toHaveBeenCalledOnce();
    const [url, opts] = mockFetch.mock.calls[0];
    expect(url).toBe("http://example.com/collections");
    expect(opts.method).toBe("POST");
    expect(opts.headers["content-type"]).toBe("application/json");
    expect(res.status).toBe(201);
  });

  it("forwards upstream response status code", async () => {
    mockFetch.mockResolvedValue(
      new Response(JSON.stringify({ detail: "Not found" }), {
        status: 404,
        headers: { "Content-Type": "application/json" },
      }),
    );

    const req = makeRequest({
      "X-Proxy-Target": "http://example.com/collections/missing",
    });
    const res = await ALL(makeContext(req));
    expect(res.status).toBe(404);
  });

  it("forwards response Content-Type header", async () => {
    mockFetch.mockResolvedValue(
      new Response('{"data": true}', {
        status: 200,
        headers: { "Content-Type": "application/geo+json" },
      }),
    );

    const req = makeRequest({
      "X-Proxy-Target": "http://example.com/search",
    });
    const res = await ALL(makeContext(req));
    expect(res.headers.get("Content-Type")).toBe("application/geo+json");
  });

  it("returns 403 when target resolves to loopback (SSRF guard)", async () => {
    const req = makeRequest({
      "X-Proxy-Target": "http://127.0.0.1:9999/collections",
    });
    const res = await ALL(makeContext(req));
    expect(res.status).toBe(403);
    const body = await res.json();
    expect(body.error).toMatch(/private|loopback/i);
    expect(mockFetch).not.toHaveBeenCalled();
  });

  it("returns 413 when request body exceeds size cap", async () => {
    const big = "x".repeat(16);
    const req = makeRequest(
      {
        "X-Proxy-Target": "http://example.com/collections",
        "Content-Type": "application/json",
        "Content-Length": String(10 * 1024 * 1024),
      },
      { method: "POST", body: big },
    );
    const res = await ALL(makeContext(req));
    expect(res.status).toBe(413);
    expect(mockFetch).not.toHaveBeenCalled();
  });

  it("returns 403 when Sec-Fetch-Site is cross-site", async () => {
    const req = makeRequest({
      "X-Proxy-Target": "http://example.com/collections",
      "Sec-Fetch-Site": "cross-site",
    });
    const res = await ALL(makeContext(req));
    expect(res.status).toBe(403);
    const body = await res.json();
    expect(body.error).toMatch(/Cross-site/);
    expect(mockFetch).not.toHaveBeenCalled();
  });

  it("allows same-origin Sec-Fetch-Site", async () => {
    mockFetch.mockResolvedValue(
      new Response("{}", {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    const req = makeRequest({
      "X-Proxy-Target": "http://example.com/collections",
      "Sec-Fetch-Site": "same-origin",
    });
    const res = await ALL(makeContext(req));
    expect(res.status).toBe(200);
  });

  it("returns 401 when PROXY_AUTH_TOKEN is set and X-Proxy-Auth is missing", async () => {
    vi.stubEnv("PROXY_AUTH_TOKEN", "supersecret");
    const req = makeRequest({
      "X-Proxy-Target": "http://example.com/collections",
    });
    const res = await ALL(makeContext(req));
    expect(res.status).toBe(401);
    expect(mockFetch).not.toHaveBeenCalled();
  });

  it("returns 401 when X-Proxy-Auth does not match PROXY_AUTH_TOKEN", async () => {
    vi.stubEnv("PROXY_AUTH_TOKEN", "supersecret");
    const req = makeRequest({
      "X-Proxy-Target": "http://example.com/collections",
      "X-Proxy-Auth": "wrong",
    });
    const res = await ALL(makeContext(req));
    expect(res.status).toBe(401);
    expect(mockFetch).not.toHaveBeenCalled();
  });

  it("forwards request when X-Proxy-Auth matches PROXY_AUTH_TOKEN", async () => {
    vi.stubEnv("PROXY_AUTH_TOKEN", "supersecret");
    mockFetch.mockResolvedValue(
      new Response("{}", {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    const req = makeRequest({
      "X-Proxy-Target": "http://example.com/collections",
      "X-Proxy-Auth": "supersecret",
    });
    const res = await ALL(makeContext(req));
    expect(res.status).toBe(200);
    expect(mockFetch).toHaveBeenCalledOnce();
  });

  it("returns 502 when upstream fetch fails", async () => {
    mockFetch.mockRejectedValue(new Error("Connection refused"));

    const req = makeRequest({
      "X-Proxy-Target": "http://example.com/collections",
    });
    const res = await ALL(makeContext(req));
    expect(res.status).toBe(502);
    const body = await res.json();
    expect(body.error).toMatch(/Connection refused/);
  });
});

describe("proxy API route: registered-catalog gate (#265)", () => {
  const ok = () =>
    mockFetch.mockImplementation(async () => new Response("{}", { status: 200 }));
  const go = (
    target: string,
    init: Record<string, string> = {},
    opts: { method?: string; body?: string } = {},
  ) => ALL(makeContext(makeRequest({ "X-Proxy-Target": target, ...init }, opts)));

  async function refused(target: string) {
    const res = await go(target);
    expect(res.status).toBe(403);
    expect((await res.json()).code).toBe("proxy_target_not_registered");
    expect(mockFetch).not.toHaveBeenCalled();
  }

  it("refuses a host that only starts with a registered host", async () => {
    registry.urls = ["https://a.com"];
    await refused("https://a.com.evil.com/collections");
  });

  it("refuses a sibling path that only shares a prefix", async () => {
    registry.urls = ["https://a.com/api"];
    await refused("https://a.com/api2/collections");
  });

  it("refuses userinfo tricks", async () => {
    registry.urls = ["https://a.com"];
    await refused("https://a.com@evil.com/collections");
    await refused("https://a.com:pw@evil.com/");
    await refused("https://user@a.com/collections");
  });

  it("refuses dot-segment escapes", async () => {
    registry.urls = ["https://a.com/api"];
    await refused("https://a.com/api/../admin");
    await refused("https://a.com/api/%2e%2e/admin");
  });

  it("refuses a different scheme or port", async () => {
    registry.urls = ["https://a.com"];
    await refused("http://a.com/x");
    await refused("https://a.com:8443/x");
  });

  it("refuses everything when nothing is registered", async () => {
    registry.urls = [];
    await refused("http://example.com/collections");
  });

  it("ignores a caller-set X-Proxy-Endpoint", async () => {
    registry.urls = ["https://a.com"];
    const res = await go("https://evil.com/x", {
      "X-Proxy-Endpoint": "https://evil.com",
    });
    expect(res.status).toBe(403);
    expect(mockFetch).not.toHaveBeenCalled();
  });

  it("allows a registered host, path below it, and forwards the parsed href", async () => {
    registry.urls = ["https://a.com/api"];
    vi.stubEnv("SAFE_FETCH_ALLOW_HOSTS", "a.com");
    ok();
    const res = await go("HTTPS://A.com:443/api/collections/../search?limit=1");
    expect(res.status).toBe(200);
    expect(mockFetch.mock.calls[0][0]).toBe("https://a.com/api/search?limit=1");
  });

  it("allows the registered origin root and a trailing-slash path", async () => {
    registry.urls = ["https://a.com"];
    vi.stubEnv("SAFE_FETCH_ALLOW_HOSTS", "a.com");
    ok();
    expect((await go("https://a.com")).status).toBe(200);
    expect((await go("https://a.com/")).status).toBe(200);
  });

  it("allows POST /search on a registered catalog", async () => {
    registry.urls = ["https://a.com"];
    vi.stubEnv("SAFE_FETCH_ALLOW_HOSTS", "a.com");
    ok();
    const res = await go(
      "https://a.com/search",
      { "Content-Type": "application/json" },
      { method: "POST", body: "{}" },
    );
    expect(res.status).toBe(200);
  });

  describe("STAC Index allowance", () => {
    const LIST = "https://stacindex.org/api/catalogs";
    beforeEach(() => {
      registry.urls = [];
      vi.stubEnv("SAFE_FETCH_ALLOW_HOSTS", "stacindex.org");
    });

    it("allows the exact list URL for GET with nothing registered", async () => {
      ok();
      expect((await go(LIST)).status).toBe(200);
      expect(mockFetch.mock.calls[0][0]).toBe(LIST);
    });

    it("is GET only", async () => {
      const res = await go(LIST, {}, { method: "POST", body: "{}" });
      expect(res.status).toBe(403);
      expect((await res.json()).code).toBe("proxy_target_not_registered");
      expect(mockFetch).not.toHaveBeenCalled();
    });

    it("is the exact URL, not a prefix of it", async () => {
      await refused("https://stacindex.org/api/catalogs/1");
      await refused("https://stacindex.org/api/catalogs?x=1");
      await refused("https://stacindex.org/api");
    });
  });

  describe("redirects", () => {
    const redirectTo = (location: string) =>
      mockFetch.mockImplementation(async (url: string) =>
        url === "http://example.com/collections"
          ? new Response(null, { status: 302, headers: { location } })
          : new Response("{}", { status: 200 }),
      );

    it("refuses a redirect that leaves the registered catalogs", async () => {
      vi.stubEnv("SAFE_FETCH_ALLOW_HOSTS", "example.com,other.example");
      registry.urls = ["http://example.com"];
      redirectTo("http://other.example/steal");
      const res = await go("http://example.com/collections");
      expect(res.status).toBe(403);
      expect(mockFetch).toHaveBeenCalledTimes(1);
    });

    it("follows a redirect that stays inside a registered catalog", async () => {
      registry.urls = ["http://example.com"];
      redirectTo("/collections/");
      const res = await go("http://example.com/collections");
      expect(res.status).toBe(200);
      expect(mockFetch).toHaveBeenCalledTimes(2);
    });

    it("follows a redirect into another registered catalog", async () => {
      vi.stubEnv("SAFE_FETCH_ALLOW_HOSTS", "example.com,other.example");
      registry.urls = ["http://example.com", "http://other.example/api"];
      redirectTo("http://other.example/api/collections");
      const res = await go("http://example.com/collections");
      expect(res.status).toBe(200);
    });
  });

  it("answers 500 (and fetches nothing) when the registry cannot be read", async () => {
    registry.fail = true;
    const res = await go("http://example.com/collections");
    expect(res.status).toBe(500);
    expect(mockFetch).not.toHaveBeenCalled();
  });

  it("still answers 401 with the login-required header before the gate", async () => {
    const res = await ALL(
      makeContext(makeRequest({ "X-Proxy-Target": "https://evil.com" }), ANONYMOUS),
    );
    expect(res.status).toBe(401);
    expect(res.headers.get("X-Proxy-Login-Required")).toBe("1");
  });
});

// #267. Every proxied request is the same URL (/api/proxy) with the catalog in
// the X-Proxy-Target request header, and the answer depends on the caller's
// session. HTTP caches key on the URL, so a stored response could be reused for
// another catalog, or shown after sign-out instead of the 401. `no-store`
// (RFC 9111 5.2.2.5) forbids storing the response at all, so there is nothing to
// reuse: no dependency on Vary handling and no stale-while-fresh window. It must
// be the only cache directive, and no validators (etag / last-modified) may be
// passed through, since revalidation is not forwarded upstream.
describe("proxy API route: never cacheable (#267)", () => {
  const go = (
    target: string,
    opts: { method?: string; body?: string } = {},
    auth: unknown = SIGNED_IN,
  ) =>
    ALL(makeContext(makeRequest({ "X-Proxy-Target": target }, opts), auth));

  function expectUncacheable(res: Response) {
    expect(res.headers.get("Cache-Control")).toBe("no-store");
    expect(res.headers.has("ETag")).toBe(false);
    expect(res.headers.has("Last-Modified")).toBe(false);
    expect(res.headers.has("Expires")).toBe(false);
  }

  it("overrides an upstream public, max-age cache policy and drops its validators", async () => {
    mockFetch.mockResolvedValue(
      new Response("{}", {
        status: 200,
        headers: {
          "Content-Type": "application/json",
          "Cache-Control": "public, max-age=3600",
          ETag: '"abc"',
          "Last-Modified": "Wed, 01 Jan 2025 00:00:00 GMT",
        },
      }),
    );
    const res = await go("http://example.com/collections");
    expect(res.status).toBe(200);
    expect(res.headers.get("Content-Type")).toBe("application/json");
    expectUncacheable(res);
  });

  it("marks an upstream error uncacheable", async () => {
    mockFetch.mockResolvedValue(
      new Response("{}", {
        status: 500,
        headers: { "Cache-Control": "max-age=600", ETag: '"e"' },
      }),
    );
    const res = await go("http://example.com/collections");
    expect(res.status).toBe(500);
    expectUncacheable(res);
  });

  it("marks a POST response uncacheable", async () => {
    mockFetch.mockResolvedValue(
      new Response("{}", { status: 200, headers: { "Cache-Control": "max-age=60" } }),
    );
    const res = await go("http://example.com/search", { method: "POST", body: "{}" });
    expectUncacheable(res);
  });

  it("marks a refused redirect uncacheable", async () => {
    vi.stubEnv("SAFE_FETCH_ALLOW_HOSTS", "example.com,other.example");
    mockFetch.mockResolvedValue(
      new Response(null, { status: 302, headers: { location: "http://other.example/x" } }),
    );
    const res = await go("http://example.com/collections");
    expect(res.status).toBe(403);
    expectUncacheable(res);
  });

  it("marks an upstream failure (502) uncacheable", async () => {
    mockFetch.mockRejectedValue(new Error("boom"));
    const res = await go("http://example.com/collections");
    expect(res.status).toBe(502);
    expectUncacheable(res);
  });

  it("marks the route's own refusals uncacheable", async () => {
    const anonymous = await go("http://example.com/c", {}, ANONYMOUS);
    expect(anonymous.status).toBe(401);
    expectUncacheable(anonymous);

    const missing = await ALL(makeContext(makeRequest({})));
    expect(missing.status).toBe(400);
    expectUncacheable(missing);

    const invalid = await go("not a url");
    expect(invalid.status).toBe(400);
    expectUncacheable(invalid);

    const unregistered = await go("http://unregistered.example/c");
    expect(unregistered.status).toBe(403);
    expectUncacheable(unregistered);

    registry.fail = true;
    const broken = await go("http://example.com/c");
    expect(broken.status).toBe(500);
    expectUncacheable(broken);

    const crossSite = await ALL(
      makeContext(
        makeRequest({ "X-Proxy-Target": "http://example.com/c", "Sec-Fetch-Site": "cross-site" }),
      ),
    );
    expect(crossSite.status).toBe(403);
    expectUncacheable(crossSite);
  });
});
