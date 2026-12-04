import { describe, it, expect, vi, beforeEach } from "vitest";
import { atom } from "nanostores";
import {
  stacFetch,
  isLoginRequired,
  PROXY_SIGN_IN_MESSAGE,
} from "@/lib/stac-api/client";
import { StacApiError } from "@/lib/stac-api/types";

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

const json = (data: unknown, status: number, extra: Record<string, string> = {}) =>
  new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json", ...extra },
  });

async function failure(): Promise<StacApiError> {
  try {
    await stacFetch("/collections", { endpointUrl: EXTERNAL.url });
  } catch (e) {
    return e as StacApiError;
  }
  throw new Error("expected stacFetch to throw");
}

beforeEach(() => mockFetch.mockReset());

describe("external catalog read through /api/proxy while signed out (#212)", () => {
  it("turns the app's 401 into a sign-in message", async () => {
    mockFetch.mockResolvedValue(
      json({ error: "Authentication required", code: "unauthenticated" }, 401, {
        "X-Proxy-Login-Required": "1",
      }),
    );
    const err = await failure();
    expect(err).toBeInstanceOf(StacApiError);
    expect(err.message).toBe(PROXY_SIGN_IN_MESSAGE);
    expect(err.message).toBe("Sign in to browse external catalogs");
    expect(err.status).toBe(401);
  });

  it("leaves other errors untouched", async () => {
    mockFetch.mockResolvedValue(json({ error: "nope" }, 502));
    const err = await failure();
    expect(err.message).toMatch(/STAC API error: 502/);
  });

  it("an upstream 401 body claiming unauthenticated does not trigger the message", async () => {
    mockFetch.mockResolvedValue(
      json({ error: "x", code: "unauthenticated" }, 401),
    );
    const err = await failure();
    expect(err.message).toMatch(/STAC API error: 401/);
  });

  it("isLoginRequired ignores a 401 without the proxy's header", async () => {
    expect(await isLoginRequired(json({ error: "Unauthorized" }, 401))).toBe(false);
    expect(await isLoginRequired(new Response("x", { status: 401 }))).toBe(false);
  });
});
