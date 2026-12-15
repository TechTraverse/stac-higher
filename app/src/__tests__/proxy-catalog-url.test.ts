// @vitest-environment node
import { describe, it, expect } from "vitest";
import {
  normalizeCatalogUrl,
  targetInCatalog,
} from "@/lib/proxy/catalog-url";
import { REGISTRY_CACHE_TTL_MS } from "@/lib/proxy/constants";

describe("normalizeCatalogUrl", () => {
  it("lowercases host, drops default port and trailing slashes", () => {
    const r = normalizeCatalogUrl("HTTPS://Stac.Example.ORG:443/api/v1///");
    expect(r).toEqual({ ok: true, url: "https://stac.example.org/api/v1" });
  });

  it("keeps a non-default port", () => {
    expect(normalizeCatalogUrl("http://a.com:8080")).toEqual({
      ok: true,
      url: "http://a.com:8080",
    });
  });

  it("a bare origin has no trailing slash", () => {
    expect(normalizeCatalogUrl("https://a.com/")).toEqual({
      ok: true,
      url: "https://a.com",
    });
  });

  it.each([
    ["not a url", "invalid"],
    ["ftp://a.com", "scheme"],
    ["https://user:pw@a.com", "userinfo"],
    ["https://user@a.com", "userinfo"],
    ["https://a.com/x?q=1", "query"],
    ["https://a.com/x#frag", "query"],
    ["http://127.0.0.1:9000", "private"],
    ["http://[::1]/x", "private"],
    ["http://10.1.2.3", "private"],
    ["http://169.254.169.254/latest", "private"],
  ])("refuses %s", (raw, reason) => {
    const r = normalizeCatalogUrl(raw);
    expect(r.ok).toBe(false);
    if (!r.ok) expect(r.reason).toBe(reason);
  });

  it("collapses dot segments in the path", () => {
    expect(normalizeCatalogUrl("https://a.com/x/../y")).toEqual({
      ok: true,
      url: "https://a.com/y",
    });
  });
});

describe("targetInCatalog", () => {
  const t = (s: string) => new URL(s);

  it("accepts the catalog itself and anything below it", () => {
    expect(targetInCatalog(t("https://a.com"), "https://a.com")).toBe(true);
    expect(targetInCatalog(t("https://a.com/"), "https://a.com")).toBe(true);
    expect(targetInCatalog(t("https://a.com/collections?x=1"), "https://a.com")).toBe(true);
    expect(targetInCatalog(t("https://a.com/api"), "https://a.com/api")).toBe(true);
    expect(targetInCatalog(t("https://a.com/api/"), "https://a.com/api")).toBe(true);
    expect(targetInCatalog(t("https://a.com/api/search"), "https://a.com/api")).toBe(true);
  });

  it("matches on a path-segment boundary", () => {
    expect(targetInCatalog(t("https://a.com/ab"), "https://a.com/a")).toBe(false);
    expect(targetInCatalog(t("https://a.com/api2"), "https://a.com/api")).toBe(false);
  });

  it("refuses a host that merely starts with the catalog host", () => {
    expect(targetInCatalog(t("https://a.com.evil.com/x"), "https://a.com")).toBe(false);
    expect(targetInCatalog(t("https://evil-a.com"), "https://a.com")).toBe(false);
  });

  it("refuses userinfo tricks", () => {
    expect(targetInCatalog(t("https://a.com@evil.com/"), "https://a.com")).toBe(false);
    expect(targetInCatalog(t("https://a.com:x@evil.com/"), "https://a.com")).toBe(false);
    // Right host, but userinfo present: never forwarded.
    expect(targetInCatalog(t("https://user@a.com/x"), "https://a.com")).toBe(false);
  });

  it("refuses a different scheme or effective port", () => {
    expect(targetInCatalog(t("http://a.com/x"), "https://a.com")).toBe(false);
    expect(targetInCatalog(t("https://a.com:8443/x"), "https://a.com")).toBe(false);
    expect(targetInCatalog(t("https://a.com:443/x"), "https://a.com")).toBe(true);
  });

  it("compares host case-insensitively", () => {
    expect(targetInCatalog(t("https://A.COM/x"), "https://a.com")).toBe(true);
  });

  it("refuses dot-segment escapes out of the catalog path", () => {
    expect(targetInCatalog(t("https://a.com/api/../admin"), "https://a.com/api")).toBe(false);
    expect(targetInCatalog(t("https://a.com/api/%2e%2e/admin"), "https://a.com/api")).toBe(false);
    expect(targetInCatalog(t("https://a.com/api/%2E%2E/admin"), "https://a.com/api")).toBe(false);
  });

  it("path comparison is case-sensitive", () => {
    expect(targetInCatalog(t("https://a.com/API/x"), "https://a.com/api")).toBe(false);
  });
});

it("exposes the registry cache TTL to the browser bundle", () => {
  expect(REGISTRY_CACHE_TTL_MS).toBe(15_000);
});
