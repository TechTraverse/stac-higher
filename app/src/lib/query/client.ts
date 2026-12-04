import { QueryClient } from "@tanstack/react-query";
import { retryUnlessLoginRequired } from "@/lib/stac-api/login-required";

export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 30_000,
      retry: retryUnlessLoginRequired,
      refetchOnWindowFocus: false,
    },
  },
});
