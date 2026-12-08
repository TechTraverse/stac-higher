/**
 * Built-in-catalog BFF seam (ADR 0008): the single source of truth for which
 * catalog paths are transaction endpoints and where the built-in catalog
 * lives.
 *
 * Both the BFF route (`/api/catalog/[...path]` — forwards a request iff it
 * matches) and the permission guard (`lib/authz/permissions.ts` — gates and
 * audits the same match) call `matchCatalogTransaction`, so "forwardable" and
 * "gated+audited" are the same set by construction. A shape added here is
 * automatically both; the two can never drift apart — drift would reopen the
 * exact audit gap I-50 closed.
 */
import { runtimeConfigValue } from "@/lib/runtime-config/server";

export interface CatalogTransaction {
  action: "create" | "update" | "delete";
  resourceType: "catalog_collection" | "catalog_item";
  /** Known for update/delete (from the path); null for create — the guard
   * fills it from the upstream 200/201 body (STAC returns the object). */
  resourceId: string | null;
}

/**
 * THE single-decode function for catalog id segments, shared by the BFF route
 * (which refuses on null) and the permission guard's classifier (which keeps
 * the raw text on a malformed escape; the route then 400s that request).
 */
export function decodeCatalogSegment(seg: string): string | null {
  try {
    return decodeURIComponent(seg);
  } catch {
    return null;
  }
}
const decodeSegment = (seg: string): string => decodeCatalogSegment(seg) ?? seg;

const CATALOG_PREFIX = "/api/catalog/";

/**
 * The catalog-relative path of a request, taken from the RAW (still-encoded)
 * pathname of `request.url`. The guard and the BFF route both classify this
 * string, never Astro's decoded `context.url`/`params.path`, so
 * forwarded ≡ gated + audited. Null when the pathname is not under
 * `/api/catalog/`.
 */
export function rawCatalogPath(requestUrl: string): string | null {
  const { pathname } = new URL(requestUrl);
  return pathname.startsWith(CATALOG_PREFIX)
    ? pathname.slice(CATALOG_PREFIX.length)
    : null;
}

/**
 * Classify a catalog-relative path (e.g. `collections/c1/items/i1`) as a
 * transaction, or null for everything else (reads, /search, arbitrary paths).
 */
export function matchCatalogTransaction(
  method: string,
  path: string,
): CatalogTransaction | null {
  const m = method.toUpperCase();

  if (m === "POST" && path === "collections") {
    return { action: "create", resourceType: "catalog_collection", resourceId: null };
  }
  if (m === "POST" && /^collections\/[^/]+\/items$/.test(path)) {
    return { action: "create", resourceType: "catalog_item", resourceId: null };
  }

  const collection = path.match(/^collections\/([^/]+)$/);
  if (collection) {
    if (m === "PUT" || m === "PATCH") {
      return {
        action: "update",
        resourceType: "catalog_collection",
        resourceId: decodeSegment(collection[1]),
      };
    }
    if (m === "DELETE") {
      return {
        action: "delete",
        resourceType: "catalog_collection",
        resourceId: decodeSegment(collection[1]),
      };
    }
  }

  const item = path.match(/^collections\/([^/]+)\/items\/([^/]+)$/);
  if (item) {
    const resourceId = `${decodeSegment(item[1])}/${decodeSegment(item[2])}`;
    if (m === "PUT" || m === "PATCH") {
      return { action: "update", resourceType: "catalog_item", resourceId };
    }
    if (m === "DELETE") {
      return { action: "delete", resourceType: "catalog_item", resourceId };
    }
  }

  return null;
}

/**
 * Where the BFF forwards to. `BUILTIN_CATALOG_URL` first (in a cluster, the
 * internal service address), else the browser-facing public URL from the
 * runtime config. The client derives its built-in entry (and thus the
 * `builtIn` flag that triggers BFF routing) from that same runtime value.
 */
export function builtinCatalogUrl(): string {
  return (
    process.env.BUILTIN_CATALOG_URL?.trim() || runtimeConfigValue("builtInCatalogUrl")
  ).replace(/\/+$/, "");
}
