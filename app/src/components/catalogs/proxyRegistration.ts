import type { QueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { ensureProxyRegistration } from "@/lib/proxy/queries";

export const NEEDS_OPERATOR_MESSAGE =
  "An operator must allow this catalog for the server proxy before it can be browsed with \"Proxy through server\" on.";

/**
 * Called when a catalog is saved with the proxy on (#265): an operator or
 * admin registers it with the server (nothing happens if it is already
 * registered); anyone else is told an operator must. The catalog itself is
 * saved either way; the proxy refuses it, with a clear message, until then.
 */
export async function registerCatalogsForProxy(
  qc: QueryClient,
  catalogs: { url: string; name: string }[],
): Promise<void> {
  let registered = 0;
  let needsOperator = 0;
  const invalid: string[] = [];
  let failed = 0;
  for (const c of catalogs) {
    try {
      const r = await ensureProxyRegistration(qc, c.url, c.name);
      if (r === "registered") registered++;
      else if (r === "needs_operator") needsOperator++;
      else if (typeof r === "object") invalid.push(`${c.name}: ${r.invalid}`);
    } catch {
      failed++;
    }
  }
  if (registered > 0) {
    toast.success(
      registered === 1
        ? "Catalog allowed for the server proxy"
        : `${registered} catalogs allowed for the server proxy`,
    );
  }
  if (needsOperator > 0) toast.warning(NEEDS_OPERATOR_MESSAGE);
  for (const message of invalid) toast.error(message);
  if (failed > 0) {
    toast.error("Could not allow the catalog for the server proxy; try again");
  }
}
