/**
 * URL rules for the proxy's registered-catalog allowlist (#265). Pure, so the
 * route, the registration endpoint and the tests share one definition.
 *
 * Both sides are compared as PARSED URLs: `new URL()` lowercases the host,
 * drops a default port, and resolves `..` and `%2e%2e` segments, which a
 * string `startsWith` on the raw header never did.
 */
import { isIP } from "node:net";
import { isPrivateAddress } from "@/lib/http/safe-fetch";

export type NormalizeResult =
  | { ok: true; url: string }
  | {
      ok: false;
      reason: "invalid" | "scheme" | "userinfo" | "query" | "private";
      message: string;
    };

function fail(
  reason: Extract<NormalizeResult, { ok: false }>["reason"],
  message: string,
): NormalizeResult {
  return { ok: false, reason, message };
}

/** Canonical stored form: `origin + pathname`, no trailing slash. Refuses what
 * the outbound guard would refuse on syntax alone (literal private hosts);
 * names that RESOLVE to private space are still caught by `safeFetch`. */
export function normalizeCatalogUrl(raw: string): NormalizeResult {
  let u: URL;
  try {
    u = new URL(raw.trim());
  } catch {
    return fail("invalid", "Not a valid URL");
  }
  if (u.protocol !== "http:" && u.protocol !== "https:") {
    return fail("scheme", "URL must use http or https");
  }
  if (u.username || u.password) {
    return fail("userinfo", "URL must not contain credentials");
  }
  if (u.search || u.hash) {
    return fail("query", "URL must not contain a query or fragment");
  }
  const host = u.hostname.replace(/^\[|\]$/g, "");
  if (isIP(host) && isPrivateAddress(host)) {
    return fail("private", "URL points at a private or loopback address");
  }
  return { ok: true, url: u.origin + u.pathname.replace(/\/+$/, "") };
}

/** True when `target` is the catalog URL or below it: same scheme, host and
 * effective port, and a pathname equal to the catalog's or under it at a
 * segment boundary. A target carrying userinfo never matches. `catalogUrl` is
 * a stored (normalized) value. */
export function targetInCatalog(target: URL, catalogUrl: string): boolean {
  if (target.username || target.password) return false;
  let catalog: URL;
  try {
    catalog = new URL(catalogUrl);
  } catch {
    return false;
  }
  if (target.origin !== catalog.origin) return false;
  const base = catalog.pathname.replace(/\/+$/, "");
  return target.pathname === base || target.pathname.startsWith(`${base}/`);
}
