/**
 * /api/proxy-catalogs — the external catalogs `/api/proxy` may reach (#265).
 *
 * GET  — any signed-in caller: the registered list (the browser needs it to
 *        know whether a catalog it wants proxied is already allowed).
 * POST — operator|admin (the guard role-checks and audits; checked here too).
 *        Body `{ url, name? }`; the URL is normalized and validated. Idempotent:
 *        201 for a new registration, 200 with the existing row otherwise.
 *
 * The list is global (not per-group): registering a catalog lets every
 * signed-in user browse it through the server.
 */
import type { APIRoute } from "astro";
import { authzError } from "@/lib/authz/guard";
import { canMutate } from "@/lib/authz/permissions";
import { jsonResponse } from "@/lib/http/response";
import { normalizeCatalogUrl } from "@/lib/proxy/catalog-url";
import { listProxyCatalogs, registerProxyCatalog } from "@/lib/proxy/storage";

export const GET: APIRoute = async ({ locals }) => {
  if (!locals.auth?.authenticated) {
    return authzError(
      401,
      "unauthenticated",
      "Authentication required to list proxy catalogs",
    );
  }
  try {
    return jsonResponse(200, { catalogs: await listProxyCatalogs() });
  } catch (err) {
    const message = err instanceof Error ? err.message : "Unknown error";
    return jsonResponse(500, { error: message });
  }
};

export const POST: APIRoute = async ({ request, locals }) => {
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

  const body = (await request.json().catch(() => null)) as {
    url?: unknown;
    name?: unknown;
  } | null;
  if (typeof body?.url !== "string") {
    return jsonResponse(400, { error: "url is required", code: "invalid_url" });
  }
  const normalized = normalizeCatalogUrl(body.url);
  if (!normalized.ok) {
    return jsonResponse(400, { error: normalized.message, code: "invalid_url" });
  }
  const name =
    typeof body.name === "string" && body.name.trim()
      ? body.name.trim().slice(0, 200)
      : null;

  try {
    const { catalog, created } = await registerProxyCatalog({
      url: normalized.url,
      name,
      createdBy: auth.identity.sub,
    });
    // #309: name the URL in the audit row, as the removal row does. It never
    // carries credentials (normalizeCatalogUrl refuses userinfo).
    locals.auditDetail = { url: catalog.url, name: catalog.name };
    return jsonResponse(created ? 201 : 200, catalog);
  } catch (err) {
    const message = err instanceof Error ? err.message : "Unknown error";
    return jsonResponse(500, { error: message });
  }
};
