/**
 * /api/proxy-catalogs/[id] — remove a registered catalog (#265). operator|admin
 * (the guard role-checks and audits, with the removed
 * URL and name in the row's detail (#309); checked here too). The proxy stops
 * accepting that catalog at once in this process and within the registry
 * cache TTL on other pods.
 */
import type { APIRoute } from "astro";
import { authzError } from "@/lib/authz/guard";
import { canMutate } from "@/lib/authz/permissions";
import { isUuid } from "@/lib/connections/access";
import { jsonResponse } from "@/lib/http/response";
import { deleteProxyCatalog } from "@/lib/proxy/storage";

export const DELETE: APIRoute = async ({ params, locals }) => {
  const auth = locals.auth;
  if (!auth?.authenticated) {
    return authzError(
      401,
      "unauthenticated",
      "Authentication required for this action",
    );
  }
  if (!canMutate(auth.identity)) {
    return authzError(
      403,
      "forbidden",
      "This action requires the operator or admin role",
    );
  }
  if (!isUuid(params.id)) {
    return jsonResponse(404, { error: "Catalog not found" });
  }
  try {
    const removed = await deleteProxyCatalog(params.id);
    if (!removed) return jsonResponse(404, { error: "Catalog not found" });
    // #309: the row is gone after this, so the audit row is the only record
    // of which catalog was removed. The URL never carries credentials
    // (normalizeCatalogUrl refuses userinfo).
    locals.auditDetail = { url: removed.url, name: removed.name };
    return jsonResponse(200, { deleted: true });
  } catch (err) {
    const message = err instanceof Error ? err.message : "Unknown error";
    return jsonResponse(500, { error: message });
  }
};
