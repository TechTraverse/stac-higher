import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { stacKeys } from "./keys";
import {
  searchItems,
  searchNextPage,
  usableNextLink,
  getLandingPage,
} from "@/lib/stac-api/search";
import type { StacLink, StacSearchBody } from "@/lib/stac-api/types";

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
  });
}

export function useLandingPage(endpointUrl: string) {
  return useQuery({
    queryKey: stacKeys.landing(endpointUrl),
    queryFn: () => getLandingPage(endpointUrl),
    enabled: !!endpointUrl,
  });
}
