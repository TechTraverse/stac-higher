import { $builtInCatalog } from "@/stores/catalogStore";
import { PROXY_SIGN_IN_MESSAGE, stacFetch } from "./client";
import { StacApiError } from "./types";
import type {
  StacCollection,
  StacCollectionsResponse,
  StacLink,
} from "./types";

/** Per-page size requested; servers may honour less (the built-in default is 10). */
export const COLLECTIONS_PAGE_LIMIT = 100;
/** Hard cap on pages followed, so a misbehaving server cannot loop forever. */
export const MAX_COLLECTION_PAGES = 20;

/**
 * Turn a `next` link into a path for `stacFetch`, or null when it must not be
 * followed: not a GET link, not under the catalog's own base URL, or not a
 * collections listing. Going back through `stacFetch` (with the path relative
 * to the base) keeps proxy routing and the endpoint rules intact.
 */
function nextPath(
  link: StacLink,
  baseUrl: string,
  currentPath: string,
): string | null {
  const method = (link as { method?: string }).method;
  if (method && method.toUpperCase() !== "GET") return null;
  if ((link as { body?: unknown }).body !== undefined) return null;
  try {
    const base = new URL(baseUrl.replace(/\/+$/, "") + "/");
    // Relative hrefs resolve against the page they came from.
    const next = new URL(
      link.href,
      `${baseUrl.replace(/\/+$/, "")}${currentPath}`,
    );
    if (next.origin !== base.origin) return null;
    if (!next.pathname.startsWith(base.pathname)) return null;
    const path = `/${next.pathname.slice(base.pathname.length)}${next.search}`;
    return next.pathname.slice(base.pathname.length) === "collections"
      ? path
      : null;
  } catch {
    return null;
  }
}

const asList = (c: unknown): StacCollection[] => (Array.isArray(c) ? c : []);

/**
 * All collections, following `rel: "next"` links (STAC API servers page this
 * response). The result is the first page's envelope with every page's
 * collections merged in; `truncated` is set when a next link existed but was
 * not followed (page cap, repeated link, off-catalog or non-GET link).
 */
export async function getCollections(
  endpointUrl?: string,
  signal?: AbortSignal,
): Promise<StacCollectionsResponse> {
  const baseUrl = endpointUrl ?? $builtInCatalog.get()?.url ?? "";
  const firstPath = `/collections?limit=${COLLECTIONS_PAGE_LIMIT}`;
  const first = await stacFetch<StacCollectionsResponse>(firstPath, {
    endpointUrl,
    signal,
  });

  const collections = [...asList(first.collections)];
  const seen = new Set([firstPath]);
  let page = first;
  let currentPath = firstPath;
  let pages = 1;
  let truncated = false;
  for (;;) {
    const link = page.links?.find((l) => l.rel === "next");
    if (!link) break;
    const path = nextPath(link, baseUrl, currentPath);
    if (!path || seen.has(path) || pages >= MAX_COLLECTION_PAGES) {
      truncated = true;
      break;
    }
    seen.add(path);
    let fetched: StacCollectionsResponse | undefined;
    // One retry for a transient failure; aborts are never retried.
    for (let attempt = 0; attempt < 2 && !fetched; attempt++) {
      try {
        fetched = await stacFetch<StacCollectionsResponse>(path, {
          endpointUrl,
          signal,
        });
      } catch (err) {
        if (signal?.aborted) throw err;
        // Signed out: not transient, and a partial list would hide it.
        if (err instanceof StacApiError && err.message === PROXY_SIGN_IN_MESSAGE) {
          throw err;
        }
        if (attempt === 1) {
          // Path only: the query string is a paging cursor, never a credential.
          console.warn(
            `getCollections: page failed after retry (${path.split("?")[0]}); returning a partial list`,
            err instanceof Error ? err.message : err,
          );
        }
      }
    }
    if (!fetched) {
      truncated = true;
      break;
    }
    page = fetched;
    pages++;
    currentPath = path;
    collections.push(...asList(page.collections));
  }

  if (pages === 1 && !truncated && Array.isArray(first.collections)) return first;
  return {
    ...first,
    collections,
    links: (first.links ?? []).filter((l) => l.rel !== "next"),
    numberReturned: collections.length,
    ...(truncated ? { truncated: true } : {}),
  };
}

export function getCollection(collectionId: string, endpointUrl?: string) {
  return stacFetch<StacCollection>(`/collections/${encodeURIComponent(collectionId)}`, {
    endpointUrl,
  });
}

export function createCollection(data: StacCollection, endpointUrl?: string) {
  return stacFetch<StacCollection>("/collections", {
    method: "POST",
    body: data,
    endpointUrl,
  });
}

export function updateCollection(
  collectionId: string,
  data: StacCollection,
  endpointUrl?: string,
) {
  return stacFetch<StacCollection>(
    `/collections/${encodeURIComponent(collectionId)}`,
    { method: "PUT", body: data, endpointUrl },
  );
}

export function deleteCollection(collectionId: string, endpointUrl?: string) {
  return stacFetch<void>(`/collections/${encodeURIComponent(collectionId)}`, {
    method: "DELETE",
    endpointUrl,
  });
}
