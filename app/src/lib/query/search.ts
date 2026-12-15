import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { stacKeys } from "./keys";
import { retryUnlessLoginRequired } from "@/lib/stac-api/login-required";
import {
  isFilterRejection,
  searchItems,
  searchNextPage,
  usableNextLink,
  getLandingPage,
} from "@/lib/stac-api/search";
import type { StacLink, StacSearchBody } from "@/lib/stac-api/types";

/**
 * The search query's retry rule: the app default (one retry; none for the
 * proxy's sign-in or not-registered refusals) minus a filter the catalog
 * rejected (#312). Scoped to search, so no other query changes.
 */
export function searchRetry(params: StacSearchBody | null) {
  return (failureCount: number, error: unknown): boolean =>
    !isFilterRejection(error, params) &&
    retryUnlessLoginRequired(failureCount, error);
}

/**
 * Item search, paged by following each response's `rel="next"` link (GET or
 * POST). The page param is that link; `null` is the first page.
 */
export function useStacSearch(endpointUrl: string, params: StacSearchBody | null) {
  return useInfiniteQuery({
    queryKey: params ? stacKeys.search(endpointUrl, params) : ["disabled"],
    initialPageParam: null as StacLink | null,
    queryFn: ({ pageParam, signal }) =>
      pageParam
        ? searchNextPage(pageParam, params!, endpointUrl, signal)
        : searchItems(params!, endpointUrl, signal),
    getNextPageParam: (lastPage) => usableNextLink(lastPage, endpointUrl),
    enabled: !!endpointUrl && params !== null,
    retry: searchRetry(params),
  });
}

export function useLandingPage(endpointUrl: string) {
  return useQuery({
    queryKey: stacKeys.landing(endpointUrl),
    queryFn: () => getLandingPage(endpointUrl),
    enabled: !!endpointUrl,
  });
}
