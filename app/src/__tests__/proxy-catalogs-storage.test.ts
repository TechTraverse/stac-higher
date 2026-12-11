// @vitest-environment node
import { describe, it, expect, vi, beforeEach } from "vitest";

const queryMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/db/connection", () => ({ query: queryMock }));
vi.mock("@/lib/db/migrate", () => ({ runMigrations: vi.fn(async () => {}) }));

import {
  REGISTRY_CACHE_TTL_MS,
  deleteProxyCatalog,
  invalidateRegistryCache,
  registerProxyCatalog,
  registeredCatalogUrls,
} from "@/lib/proxy/storage";

beforeEach(() => {
  queryMock.mockReset();
  invalidateRegistryCache();
});

describe("registeredCatalogUrls cache", () => {
  it("serves from memory within the TTL, then refreshes", async () => {
    queryMock.mockResolvedValue({ rows: [{ url: "https://a.com" }] });
    expect(await registeredCatalogUrls(1000)).toEqual(["https://a.com"]);
    await registeredCatalogUrls(1000 + REGISTRY_CACHE_TTL_MS - 1);
    expect(queryMock).toHaveBeenCalledTimes(1);
    await registeredCatalogUrls(1000 + REGISTRY_CACHE_TTL_MS + 1);
    expect(queryMock).toHaveBeenCalledTimes(2);
  });

  it("does not cache a failed read", async () => {
    queryMock.mockRejectedValueOnce(new Error("db down"));
    await expect(registeredCatalogUrls(1)).rejects.toThrow("db down");
    queryMock.mockResolvedValue({ rows: [] });
    expect(await registeredCatalogUrls(2)).toEqual([]);
  });

  it("register and delete drop the cache in this process", async () => {
    queryMock.mockResolvedValue({ rows: [{ url: "https://a.com" }] });
    await registeredCatalogUrls(1);
    queryMock.mockReset();
    queryMock.mockResolvedValue({ rows: [], rowCount: 1 });
    await deleteProxyCatalog("id");
    queryMock.mockReset();
    queryMock.mockResolvedValue({ rows: [] });
    expect(await registeredCatalogUrls(2)).toEqual([]);
    expect(queryMock).toHaveBeenCalledTimes(1);
  });
});

describe("registerProxyCatalog", () => {
  const row = {
    id: "i",
    url: "https://a.com",
    name: null,
    created_by: "u",
    created_at: "2026-12-09T00:00:00.000Z",
  };

  it("reports created for a new row", async () => {
    queryMock.mockResolvedValueOnce({ rows: [row] });
    const r = await registerProxyCatalog({ url: row.url, name: null, createdBy: "u" });
    expect(r.created).toBe(true);
    expect(queryMock.mock.calls[0][0]).toContain("ON CONFLICT (url) DO NOTHING");
  });

  it("returns the existing row (created: false) on a duplicate", async () => {
    queryMock.mockResolvedValueOnce({ rows: [] }).mockResolvedValueOnce({ rows: [row] });
    const r = await registerProxyCatalog({ url: row.url, name: "x", createdBy: "v" });
    expect(r).toEqual({ catalog: row, created: false });
  });
});

describe("deleteProxyCatalog (#309)", () => {
  it("returns the removed row's URL and name for the audit row", async () => {
    queryMock.mockResolvedValueOnce({
      rows: [{ url: "https://a.com", name: "A" }],
      rowCount: 1,
    });
    expect(await deleteProxyCatalog("id")).toEqual({ url: "https://a.com", name: "A" });
    expect(queryMock.mock.calls[0][0]).toContain("RETURNING url, name");
    expect(queryMock.mock.calls[0][1]).toEqual(["id"]);
  });

  it("returns null when the row was already gone, and still drops the cache", async () => {
    queryMock.mockResolvedValueOnce({ rows: [{ url: "https://a.com" }] });
    await registeredCatalogUrls(1);
    queryMock.mockResolvedValueOnce({ rows: [], rowCount: 0 });
    expect(await deleteProxyCatalog("gone")).toBeNull();
    queryMock.mockResolvedValueOnce({ rows: [] });
    expect(await registeredCatalogUrls(2)).toEqual([]);
  });
});
