/**
 * TanStack Query hooks and the registration helper for the server-proxy
 * catalog list (#265). The list is global and small; the browser uses it to
 * avoid a pointless POST (and a role error) for a catalog that is already
 * allowed.
 */
import {
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
} from "@tanstack/react-query";
import { proxyCatalogKeys } from "@/lib/query/keys";
import {
  ProxyCatalogApiError,
  deleteProxyCatalog,
  listProxyCatalogs,
  registerProxyCatalog,
} from "./api";
import { targetInCatalog } from "./match";

export function useProxyCatalogs() {
  return useQuery({
    queryKey: proxyCatalogKeys.list(),
    queryFn: listProxyCatalogs,
  });
}

export function useRegisterProxyCatalog() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: registerProxyCatalog,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: proxyCatalogKeys.all() });
    },
  });
}

/** Remove a registered catalog (#309). The list is refreshed after a 404 too:
 * someone else removed it first. */
export function useDeleteProxyCatalog() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: deleteProxyCatalog,
    onSettled: () => qc.invalidateQueries({ queryKey: proxyCatalogKeys.all() }),
  });
}

export type ProxyRegistration =
  | "already"
  | "registered"
  | "needs_operator"
  | { invalid: string };

/**
 * Make sure the server proxy will accept `url`. Already covered by a
 * registered catalog: nothing to do. Otherwise try to register it; a caller
 * without the operator/admin role gets `needs_operator`, which the UI turns
 * into a message. Any other failure is thrown.
 */
export async function ensureProxyRegistration(
  qc: QueryClient,
  url: string,
  name: string,
): Promise<ProxyRegistration> {
  const list = await qc.fetchQuery({
    queryKey: proxyCatalogKeys.list(),
    queryFn: listProxyCatalogs,
    staleTime: 0,
  });
  let target: URL | null = null;
  try {
    target = new URL(url);
  } catch {
    // The server's validation answers for an unparseable URL.
  }
  if (target && list.some((c) => targetInCatalog(target, c.url))) {
    return "already";
  }
  try {
    await registerProxyCatalog({ url, name });
    await qc.invalidateQueries({ queryKey: proxyCatalogKeys.all() });
    return "registered";
  } catch (err) {
    if (err instanceof ProxyCatalogApiError) {
      if (err.status === 403) return "needs_operator";
      if (err.status === 400) return { invalid: err.message };
    }
    throw err;
  }
}
