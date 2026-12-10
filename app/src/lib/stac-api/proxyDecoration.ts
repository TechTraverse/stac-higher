/**
 * The fields stac-auth-proxy (v1.4.0, `AuthenticationExtensionMiddleware`)
 * adds to every catalog, collection, item and search response it returns
 * (#259). The app reads and re-reads through that proxy and has no undecorated
 * path to the stored copy, so an edit that saves what it read would store the
 * decoration. `stripProxyDecoration` removes exactly what the proxy adds:
 *
 * - `auth:schemes.oidc` = `{type: "openIdConnect", openIdConnectUrl:
 *   <.../.well-known/openid-configuration>}` (in `properties` for an item, at
 *   the top level otherwise; the proxy merges into an existing dict);
 * - one `"oidc"` appended to `auth:refs` of the links it judges to need auth;
 * - the v1.1.0 authentication extension URL in `stac_extensions`.
 *
 * The proxy always writes the scheme, so a document without it was not
 * decorated and is returned as is. The extension URL goes only when nothing
 * else on the document still uses `auth:*` (or another version of the
 * extension is listed): an owner who stored their own schemes keeps both.
 * Limit: an owner-stored entry identical to the proxy's cannot be told apart
 * from it and is removed.
 */

/** The extension URL the proxy appends (its default `extension_url`). */
export const PROXY_AUTH_EXTENSION =
  "https://stac-extensions.github.io/authentication/v1.1.0/schema.json";

const PROXY_SCHEME_NAME = "oidc";
const AUTH_EXTENSION_ANY_VERSION = /\/authentication\/v\d[^/]*\/schema(?:\.json)?$/i;

type Json = Record<string, unknown>;

const isObject = (v: unknown): v is Json => !!v && typeof v === "object" && !Array.isArray(v);

/** Exactly the scheme entry the proxy writes. */
function isProxyScheme(v: unknown): boolean {
  if (!isObject(v)) return false;
  const keys = Object.keys(v).sort();
  return (
    keys.length === 2 &&
    keys[0] === "openIdConnectUrl" &&
    keys[1] === "type" &&
    v.type === "openIdConnect" &&
    typeof v.openIdConnectUrl === "string" &&
    v.openIdConnectUrl.endsWith("/.well-known/openid-configuration")
  );
}

const hasAuthKey = (o: unknown): boolean =>
  isObject(o) && Object.keys(o).some((k) => k.startsWith("auth:"));

export function stripProxyDecoration<T extends object>(doc: T): T {
  const src = doc as unknown as Json;
  const itemLike = isObject(src.properties);
  const holder = (itemLike ? src.properties : src) as Json;
  const schemes = holder["auth:schemes"];
  if (!isObject(schemes) || !isProxyScheme(schemes[PROXY_SCHEME_NAME])) return doc;

  const { [PROXY_SCHEME_NAME]: _proxy, ...otherSchemes } = schemes;
  const cleanHolder: Json = { ...holder };
  if (Object.keys(otherSchemes).length) cleanHolder["auth:schemes"] = otherSchemes;
  else delete cleanHolder["auth:schemes"];

  const out: Json = itemLike ? { ...src, properties: cleanHolder } : cleanHolder;

  if (Array.isArray(src.links)) {
    out.links = src.links.map((link) => {
      if (!isObject(link) || !Array.isArray(link["auth:refs"])) return link;
      const refs = [...link["auth:refs"]];
      const at = refs.lastIndexOf(PROXY_SCHEME_NAME);
      if (at < 0) return link;
      refs.splice(at, 1);
      const { "auth:refs": _refs, ...rest } = link;
      return refs.length ? { ...rest, "auth:refs": refs } : rest;
    });
  }

  if (Array.isArray(src.stac_extensions) && src.stac_extensions.includes(PROXY_AUTH_EXTENSION)) {
    const urls = src.stac_extensions as string[];
    const otherVersion = urls.some(
      (u) => u !== PROXY_AUTH_EXTENSION && AUTH_EXTENSION_ANY_VERSION.test(u),
    );
    const assets = isObject(src.assets) ? Object.values(src.assets) : [];
    const stillUsed =
      hasAuthKey(out) ||
      hasAuthKey(out.properties) ||
      assets.some(hasAuthKey) ||
      ((out.links as unknown[] | undefined) ?? []).some(hasAuthKey);
    if (otherVersion || !stillUsed) {
      out.stac_extensions = urls.filter((u) => u !== PROXY_AUTH_EXTENSION);
    }
  }
  return out as unknown as T;
}
