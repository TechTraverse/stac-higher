import { describe, it, expect, vi, beforeEach } from "vitest";
import { atom } from "nanostores";
import { QueryClient } from "@tanstack/react-query";
import { stacFetch, isProxyNotRegistered } from "@/lib/stac-api/client";
import {
  PROXY_NOT_REGISTERED_MESSAGE,
  isProxyNotRegisteredError,
  retryUnlessLoginRequired,
} from "@/lib/stac-api/login-required";
import { StacApiError } from "@/lib/stac-api/types";
import { ensureProxyRegistration } from "@/lib/proxy/queries";

const mockFetch = vi.fn();
vi.stubGlobal("fetch", mockFetch);

const EXTERNAL = {
  id: "ext",
  name: "External",
  url: "https://stac.example.org",
  isDefault: false,
  proxy: true,
};
const $catalogs = atom([EXTERNAL]);
vi.mock("@/stores/catalogStore", () => ({
  get $builtInCatalog() {
    return atom(null);
  },
  get $catalogs() {
    return $catalogs;
  },
}));

const json = (data: unknown, status: number) =>
  new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });

const NOT_REGISTERED = {
  error: "This catalog is not allowed for the server proxy.",
  code: "proxy_target_not_registered",
};

async function failure(): Promise<StacApiError> {
  try {
    await stacFetch("/collections", { endpointUrl: EXTERNAL.url });
  } catch (e) {
    return e as StacApiError;
  }
  throw new Error("expected stacFetch to throw");
}

beforeEach(() => mockFetch.mockReset());

describe("proxy refuses an unregistered catalog (#265)", () => {
  it("stacFetch turns the 403 code into a specific message", async () => {
    mockFetch.mockResolvedValue(json(NOT_REGISTERED, 403));
    const err = await failure();
    expect(err).toBeInstanceOf(StacApiError);
    expect(err.message).toBe(PROXY_NOT_REGISTERED_MESSAGE);
    expect(err.status).toBe(403);
    expect(isProxyNotRegisteredError(err)).toBe(true);
    // no retry: asking again cannot change the answer
    expect(retryUnlessLoginRequired(0, err)).toBe(false);
  });

  it("an upstream 403 without the code stays a plain STAC error", async () => {
    mockFetch.mockResolvedValue(json({ error: "forbidden" }, 403));
    const err = await failure();
    expect(err.message).toMatch(/STAC API error: 403/);
    expect(isProxyNotRegisteredError(err)).toBe(false);
  });

  it("isProxyNotRegistered reads the body without consuming it", async () => {
    const res = json(NOT_REGISTERED, 403);
    expect(await isProxyNotRegistered(res)).toBe(true);
    expect((await res.json()).code).toBe("proxy_target_not_registered");
    expect(await isProxyNotRegistered(json({ code: "forbidden" }, 403))).toBe(false);
    expect(await isProxyNotRegistered(new Response("x", { status: 403 }))).toBe(false);
  });
});

describe("ensureProxyRegistration", () => {
  const qc = () => new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const listed = (urls: string[]) =>
    json({ catalogs: urls.map((url) => ({ id: "i", url, name: null, created_by: "u", created_at: "" })) }, 200);

  it("does nothing when a registered catalog already covers the URL", async () => {
    mockFetch.mockResolvedValueOnce(listed(["https://stac.example.org"]));
    const r = await ensureProxyRegistration(qc(), "https://stac.example.org/api/v1", "X");
    expect(r).toBe("already");
    expect(mockFetch).toHaveBeenCalledTimes(1);
  });

  it("registers when not covered", async () => {
    mockFetch
      .mockResolvedValueOnce(listed([]))
      .mockResolvedValueOnce(json({ id: "n", url: "https://a.com", name: "A" }, 201));
    const r = await ensureProxyRegistration(qc(), "https://a.com", "A");
    expect(r).toBe("registered");
    const [url, init] = mockFetch.mock.calls[1];
    expect(url).toBe("/api/proxy-catalogs");
    expect(JSON.parse(init.body)).toEqual({ url: "https://a.com", name: "A" });
  });

  it("reports needs_operator when the caller may not register", async () => {
    mockFetch
      .mockResolvedValueOnce(listed([]))
      .mockResolvedValueOnce(json({ error: "role", code: "forbidden" }, 403));
    expect(await ensureProxyRegistration(qc(), "https://a.com", "A")).toBe("needs_operator");
  });

  it("reports invalid with the server's message", async () => {
    mockFetch
      .mockResolvedValueOnce(listed([]))
      .mockResolvedValueOnce(json({ error: "URL points at a private or loopback address", code: "invalid_url" }, 400));
    expect(await ensureProxyRegistration(qc(), "http://10.0.0.1", "A")).toEqual({
      invalid: "URL points at a private or loopback address",
    });
  });
});
