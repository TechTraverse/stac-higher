/**
 * Pure URL containment for the proxy allowlist (#265). No imports, so the
 * browser bundle can use it too (the client asks "is this catalog already
 * registered?" with the same rule the server applies).
 */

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
