/**
 * The registered external catalogs (#265, migration 035). The app owns the
 * rows; `/api/proxy` reads them to decide what it may fetch.
 *
 * `registeredCatalogUrls()` keeps the list in process for a short TTL so a
 * proxied request is not a DB round trip, and every register/delete in THIS
 * process drops it. Another app pod sees a change within the TTL (documented
 * in docs/ISSUES.md); a failed refresh is an error, never "allow".
 */
import { query } from "@/lib/db/connection";
import { runMigrations } from "@/lib/db/migrate";
import { iso } from "@/lib/associations/storage";
import { REGISTRY_CACHE_TTL_MS } from "./constants";
import type { ProxyCatalog } from "./types";

export type { ProxyCatalog };
export { REGISTRY_CACHE_TTL_MS };

interface Row {
  id: string;
  url: string;
  name: string | null;
  created_by: string;
  created_at: Date | string;
}

const COLUMNS = "id, url, name, created_by, created_at";

function toCatalog(row: Row): ProxyCatalog {
  return {
    id: row.id,
    url: row.url,
    name: row.name,
    created_by: row.created_by,
    created_at: iso(row.created_at) ?? "",
  };
}

let cache: { urls: string[]; expires: number } | null = null;

/** Drop the in-process copy (every mutation here; tests). */
export function invalidateRegistryCache(): void {
  cache = null;
}

export async function listProxyCatalogs(): Promise<ProxyCatalog[]> {
  await runMigrations();
  const result = await query<Row>(
    `SELECT ${COLUMNS} FROM stac_higher.proxy_catalogs ORDER BY url`,
  );
  return result.rows.map(toCatalog);
}

/** Normalized URLs of every registered catalog, cached for a short TTL. */
export async function registeredCatalogUrls(
  now: number = Date.now(),
): Promise<string[]> {
  if (cache && cache.expires > now) return cache.urls;
  await runMigrations();
  const result = await query<{ url: string }>(
    `SELECT url FROM stac_higher.proxy_catalogs`,
  );
  const urls = result.rows.map((r) => r.url);
  cache = { urls, expires: now + REGISTRY_CACHE_TTL_MS };
  return urls;
}

/** Register a catalog (the URL is already normalized). Idempotent: an
 * existing row is returned untouched with `created: false`. */
export async function registerProxyCatalog(input: {
  url: string;
  name: string | null;
  createdBy: string;
}): Promise<{ catalog: ProxyCatalog; created: boolean }> {
  await runMigrations();
  const inserted = await query<Row>(
    `INSERT INTO stac_higher.proxy_catalogs (url, name, created_by)
     VALUES ($1, $2, $3)
     ON CONFLICT (url) DO NOTHING
     RETURNING ${COLUMNS}`,
    [input.url, input.name, input.createdBy],
  );
  invalidateRegistryCache();
  if (inserted.rows[0]) {
    return { catalog: toCatalog(inserted.rows[0]), created: true };
  }
  const existing = await query<Row>(
    `SELECT ${COLUMNS} FROM stac_higher.proxy_catalogs WHERE url = $1`,
    [input.url],
  );
  return { catalog: toCatalog(existing.rows[0]), created: false };
}

/** The removed row's URL and name (for the audit row), or null when it was
 * already gone. Drops this process's registry cache either way. */
export async function deleteProxyCatalog(
  id: string,
): Promise<{ url: string; name: string | null } | null> {
  await runMigrations();
  const result = await query<{ url: string; name: string | null }>(
    `DELETE FROM stac_higher.proxy_catalogs WHERE id = $1 RETURNING url, name`,
    [id],
  );
  invalidateRegistryCache();
  return result.rows[0] ?? null;
}
