import { formatStacErrorDetail } from "@stac-higher/shared";
import { stacFetch } from "./client";
import { StacApiError } from "./types";
import type {
  StacItemCollection,
  StacLandingPage,
  StacLink,
  StacSearchBody,
} from "./types";

/** Longest GET /search URL we will send; many servers and proxies cap at ~8 KB. */
export const MAX_SEARCH_URL_LENGTH = 6000;

const isTextFilter = (params: StacSearchBody): boolean =>
  typeof params.filter === "string";

/** Statuses a catalog answers when the request itself is wrong. */
const REQUEST_REJECTED = new Set([400, 422]);

/**
 * True when a search that carried a filter failed because the catalog refused
 * it: a 400/422, or a 500 the catalog explained with its own error body
 * (`code`), which is how stac-fastapi-pgstac answers a filter that parses but
 * cannot run (`id LIKE`). Asking again cannot change the answer (#312). A 500
 * without a catalog code, 408/429, 502/503/504 and network failures are not
 * this: they may be transient.
 */
export function isFilterRejection(
  err: unknown,
  params: StacSearchBody | null | undefined,
): boolean {
  if (!params?.filter) return false;
  if (!(err instanceof StacApiError)) return false;
  if (REQUEST_REJECTED.has(err.status)) return true;
  return err.status === 500 && err.code !== undefined;
}

/**
 * The search page's error line. A filter rejection reads as a sentence with
 * the catalog's reason; any other error keeps the client's message (#232). A
 * 400/422 says the filter is invalid. A catalog-explained 500 may also be a
 * timeout or a dropped connection, so it only says the catalog could not run
 * the filter.
 */
export function searchErrorMessage(
  err: unknown,
  params: StacSearchBody | null | undefined,
  fallback = "Search failed",
): string {
  if (isFilterRejection(err, params)) {
    const e = err as StacApiError;
    const reason = formatStacErrorDetail(e.detail);
    const invalid = REQUEST_REJECTED.has(e.status);
    if (!reason) {
      return invalid
        ? `The filter is invalid: the catalog rejected it (HTTP ${e.status}) without giving a reason.`
        : `The catalog could not run this filter (HTTP ${e.status}) and gave no reason.`;
    }
    const lead = invalid
      ? "The filter is invalid:"
      : "The catalog could not run this filter:";
    return `${lead} ${/[.!?…]$/.test(reason) ? reason : `${reason}.`}`;
  }
  return err instanceof Error ? err.message : fallback;
}

/** The STAC API GET form of a search (comma lists, `+`/`-` sortby, text filter). */
function searchQueryString(params: StacSearchBody): string {
  const q = new URLSearchParams();
  if (params.limit !== undefined) q.set("limit", String(params.limit));
  if (params.collections?.length) q.set("collections", params.collections.join(","));
  if (params.ids?.length) q.set("ids", params.ids.join(","));
  if (params.bbox?.length) q.set("bbox", params.bbox.join(","));
  if (params.datetime) q.set("datetime", params.datetime);
  if (params.token) q.set("token", params.token);
  if (params.fields) {
    const f = [
      ...(params.fields.includes ?? []),
      ...(params.fields.excludes ?? []).map((x) => `-${x}`),
    ];
    if (f.length) q.set("fields", f.join(","));
  }
  if (params.sortby?.length) {
    q.set(
      "sortby",
      params.sortby.map((s) => `${s.direction === "desc" ? "-" : "+"}${s.field}`).join(","),
    );
  }
  q.set("filter", params.filter as unknown as string);
  q.set("filter-lang", "cql2-text");
  return q.toString();
}

/**
 * First page of an item search. STAC API Filter only allows `cql2-json` in a
 * POST body and `cql2-text` in a GET query, so a text filter goes out as a GET
 * (and everything else as a POST body, unchanged). `intersects` has no GET
 * form: rather than silently dropping the geometry we refuse the combination.
 */
export function searchItems(
  params: StacSearchBody,
  endpointUrl?: string,
  signal?: AbortSignal,
) {
  if (!isTextFilter(params)) {
    return stacFetch<StacItemCollection>("/search", {
      method: "POST",
      body: params,
      endpointUrl,
      signal,
    });
  }
  if (params.intersects !== undefined) {
    return Promise.reject(
      new StacApiError(
        "A text (CQL2) filter cannot be combined with an area drawn on the map (intersects): the STAC API only accepts text filters in a GET request. Remove one of them.",
        0,
      ),
    );
  }
  const path = `/search?${searchQueryString(params)}`;
  if (path.length > MAX_SEARCH_URL_LENGTH) {
    return Promise.reject(
      new StacApiError(
        "The CQL2 filter is too long to send as a text filter. Shorten it.",
        0,
      ),
    );
  }
  return stacFetch<StacItemCollection>(path, { endpointUrl, signal });
}

/** A `next` link as a path under the catalog's base URL, or null if it must not be followed. */
function nextLinkPath(link: StacLink, baseUrl: string): string | null {
  try {
    const base = new URL(baseUrl.replace(/\/+$/, "") + "/");
    const next = new URL(link.href, `${base.href}search`);
    if (next.origin !== base.origin) return null;
    if (!next.pathname.startsWith(base.pathname)) return null;
    const rel = next.pathname.slice(base.pathname.length);
    // Only the search endpoint: keeps a POST link inside the read-shaped POST
    // that stacFetch allows against external catalogs.
    if (rel !== "search") return null;
    return `/${rel}${next.search}`;
  } catch {
    return null;
  }
}

/** The page's `rel="next"` link, if we can follow it; undefined ends paging. */
export function usableNextLink(
  page: { links?: StacLink[] },
  baseUrl: string,
): StacLink | undefined {
  const link = page.links?.find((l) => l.rel === "next");
  if (!link) return undefined;
  const method = (link.method ?? "GET").toUpperCase();
  if (method !== "GET" && method !== "POST") return undefined;
  return nextLinkPath(link, baseUrl) ? link : undefined;
}

/**
 * Fetch the page a `next` link points at. GET links are fetched as given;
 * POST links send their `body`, merged over the original request's body when
 * `merge` is true. Page tokens are the server's: never built here.
 */
export function searchNextPage(
  link: StacLink,
  original: StacSearchBody,
  endpointUrl: string,
  signal?: AbortSignal,
) {
  const path = nextLinkPath(link, endpointUrl);
  if (!path) {
    return Promise.reject(new StacApiError("Unsupported next-page link", 0));
  }
  if ((link.method ?? "GET").toUpperCase() === "POST") {
    const body = link.body
      ? link.merge
        ? { ...original, ...link.body }
        : link.body
      : original;
    return stacFetch<StacItemCollection>(path, {
      method: "POST",
      body,
      endpointUrl,
      signal,
    });
  }
  return stacFetch<StacItemCollection>(path, { endpointUrl, signal });
}

export function getLandingPage(endpointUrl?: string) {
  return stacFetch<StacLandingPage>("/", { endpointUrl });
}
