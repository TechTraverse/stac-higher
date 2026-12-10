/**
 * #259: stac-auth-proxy v1.4.0 decorates every STAC response it returns (the
 * authentication extension URL, `auth:schemes.oidc`, `auth:refs` on links).
 * The edit forms read through it, so the decoration must not be saved back.
 */
import { describe, it, expect } from "vitest";
import { stripProxyDecoration, PROXY_AUTH_EXTENSION } from "@/lib/stac-api/proxyDecoration";

const EO = "https://stac-extensions.github.io/eo/v1.0.0/schema.json";
const AUTH_OLD = "https://stac-extensions.github.io/authentication/v1.0.0/schema.json";
const DISCOVERY = "http://localhost:8180/realms/stac-higher/.well-known/openid-configuration";
const OIDC = { type: "openIdConnect", openIdConnectUrl: DISCOVERY };

const item = (over: Record<string, unknown> = {}, props: Record<string, unknown> = {}) => ({
  type: "Feature",
  stac_version: "1.0.0",
  stac_extensions: [EO],
  id: "i",
  geometry: null,
  properties: { datetime: "2024-01-01T00:00:00Z", "eo:cloud_cover": 3, ...props },
  links: [{ rel: "self", href: "http://x/i" }],
  assets: { data: { href: "http://x/a.tif" } },
  collection: "c",
  ...over,
});

/** What the proxy returns for the item above. */
const decorated = (links?: unknown[]) =>
  item(
    {
      stac_extensions: [EO, PROXY_AUTH_EXTENSION],
      ...(links ? { links } : {}),
    },
    { "auth:schemes": { oidc: OIDC } },
  );

describe("stripProxyDecoration", () => {
  it("removes the extension URL and auth:schemes from a decorated item", () => {
    expect(stripProxyDecoration(decorated())).toEqual(item());
  });

  it("removes the top-level scheme from a decorated collection", () => {
    const col = { type: "Collection", id: "c", stac_extensions: [] as string[], links: [] };
    const read = { ...col, stac_extensions: [PROXY_AUTH_EXTENSION], "auth:schemes": { oidc: OIDC } };
    expect(stripProxyDecoration(read)).toEqual(col);
  });

  it("removes the one auth:refs entry the proxy appended to a link", () => {
    const read = decorated([{ rel: "self", href: "http://x/i", "auth:refs": ["oidc"] }]);
    expect(stripProxyDecoration(read)).toEqual(item());
  });

  it("keeps an owner's own auth:refs next to the proxy's duplicate", () => {
    const read = decorated([{ rel: "self", href: "http://x/i", "auth:refs": ["oidc", "oidc"] }]);
    const out = stripProxyDecoration(read) as ReturnType<typeof item>;
    expect(out.links[0]).toEqual({ rel: "self", href: "http://x/i", "auth:refs": ["oidc"] });
    // ...and an owner link keeps its data, so the extension stays declared.
    expect(out.stac_extensions).toContain(PROXY_AUTH_EXTENSION);
  });

  it("keeps an owner's other schemes, and the extension that declares them", () => {
    const mine = { type: "http", scheme: "basic" };
    const read = item(
      { stac_extensions: [EO, PROXY_AUTH_EXTENSION] },
      { "auth:schemes": { oidc: OIDC, basic: mine } },
    );
    const out = stripProxyDecoration(read) as ReturnType<typeof item>;
    expect((out.properties as Record<string, unknown>)["auth:schemes"]).toEqual({ basic: mine });
    expect(out.stac_extensions).toEqual([EO, PROXY_AUTH_EXTENSION]);
  });

  it("keeps an owner's asset auth:refs and the extension", () => {
    const read = decorated();
    (read.assets as Record<string, unknown>).data = { href: "http://x/a.tif", "auth:refs": ["basic"] };
    const out = stripProxyDecoration(read) as ReturnType<typeof item>;
    expect(out.assets.data).toEqual({ href: "http://x/a.tif", "auth:refs": ["basic"] });
    expect(out.stac_extensions).toContain(PROXY_AUTH_EXTENSION);
    expect(out.properties).not.toHaveProperty("auth:schemes");
  });

  it("drops the proxy's v1.1.0 URL when the owner declared another version", () => {
    const read = item(
      { stac_extensions: [EO, AUTH_OLD, PROXY_AUTH_EXTENSION] },
      { "auth:schemes": { oidc: OIDC, basic: { type: "http" } } },
    );
    expect((stripProxyDecoration(read) as ReturnType<typeof item>).stac_extensions).toEqual([EO, AUTH_OLD]);
  });

  it("leaves an item the proxy did not decorate alone (owner's extension without the proxy's scheme)", () => {
    const mine = item(
      { stac_extensions: [EO, PROXY_AUTH_EXTENSION] },
      { "auth:schemes": { basic: { type: "http" } } },
    );
    expect(stripProxyDecoration(mine)).toEqual(mine);
    const plain = item();
    expect(stripProxyDecoration(plain)).toEqual(plain);
  });

  it("does not mistake a differently shaped oidc scheme for the proxy's", () => {
    const mine = item(
      { stac_extensions: [EO, PROXY_AUTH_EXTENSION] },
      { "auth:schemes": { oidc: { type: "openIdConnect", openIdConnectUrl: DISCOVERY, description: "mine" } } },
    );
    expect(stripProxyDecoration(mine)).toEqual(mine);
  });

  it("is idempotent and does not mutate its input", () => {
    const read = decorated([{ rel: "self", href: "http://x/i", "auth:refs": ["oidc"] }]);
    const before = JSON.stringify(read);
    const once = stripProxyDecoration(read);
    expect(JSON.stringify(read)).toBe(before);
    expect(stripProxyDecoration(once)).toEqual(once);
  });
});
