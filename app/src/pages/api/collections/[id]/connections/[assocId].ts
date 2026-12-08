/**
 * /api/collections/[id]/connections/[assocId] — get / update / delete an
 * ingest association (ROADMAP §5.1, §7 — Phase 4). `[id]` = collection id.
 *
 * GET    — any authenticated caller who can SEE the association.
 * PUT    — operator|admin who can see it; patches enabled/config/expectation.
 *          `storage_mode: reference` stays restricted to s3 connections.
 * DELETE — operator|admin who can see it. Soft-delete (ADR 0009): history
 *          rows (ingest_files, delivery_log) are retained; responds 200 with
 *          the counted impact, or 409 `{ retryable: true }` when an
 *          ingest holds the rows (#219).
 *
 * A non-visible or wrong-collection association is a 404 (existence is
 * group-scoped). Role + audit live in the guard; re-checked here for defense.
 */
import type { APIRoute } from "astro";
import { jsonResponse } from "@/lib/http/response";
import {
  loadVisibleAssociation,
  refuseUnusableExtractor,
  resolveUsableConnection,
} from "@/lib/associations/access";
import { parseAssociationUpdate } from "@/lib/associations/schemas";
import {
  associationDeleteImpact,
  deleteAssociation,
  toApiAssociation,
  updateAssociation,
} from "@/lib/associations/storage";
import { isLockTimeout, lockBusyBody } from "@/lib/db/bulk";

export const GET: APIRoute = async ({ params, locals }) => {
  try {
    const loaded = await loadVisibleAssociation(
      locals.auth,
      params.id,
      params.assocId,
      false,
    );
    if ("response" in loaded) return loaded.response;
    return jsonResponse(200, toApiAssociation(loaded.association));
  } catch (err) {
    const message = err instanceof Error ? err.message : "Unknown error";
    return jsonResponse(500, { error: message });
  }
};

export const PUT: APIRoute = async ({ params, request, locals }) => {
  try {
    const loaded = await loadVisibleAssociation(
      locals.auth,
      params.id,
      params.assocId,
      true,
    );
    if ("response" in loaded) return loaded.response;
    const existing = loaded.association;

    const body = await request.json().catch(() => null);
    const parsed = parseAssociationUpdate(body, existing.direction);
    if (!parsed.success) {
      return jsonResponse(400, {
        error: "Validation failed",
        details: parsed.error.issues,
      });
    }
    const data = parsed.data;

    if (data.config && existing.direction === "ingest" && locals.auth?.authenticated) {
      const connection = await resolveUsableConnection(
        locals.auth.identity,
        existing.connection_id,
      );
      if ("response" in connection) return connection.response;
      if (
        "storage_mode" in data.config &&
        data.config.storage_mode === "reference" &&
        connection.protocol !== "s3"
      ) {
        return jsonResponse(400, {
          error: "storage_mode 'reference' requires an object-store (s3) connection",
        });
      }
      const refused = await refuseUnusableExtractor(data.config, connection.group_id);
      if (refused) return refused;
    }

    const updated = await updateAssociation(existing.id, {
      enabled: data.enabled,
      config: data.config,
      expectation: data.expectation,
    });
    if (!updated) return jsonResponse(404, { error: "Association not found" });
    return jsonResponse(200, toApiAssociation(updated));
  } catch (err) {
    const message = err instanceof Error ? err.message : "Unknown error";
    return jsonResponse(500, { error: message });
  }
};

export const DELETE: APIRoute = async ({ params, locals }) => {
  try {
    const loaded = await loadVisibleAssociation(
      locals.auth,
      params.id,
      params.assocId,
      true,
    );
    if ("response" in loaded) return loaded.response;
    const impact = await associationDeleteImpact(loaded.association.id);
    const deleted = await deleteAssociation(loaded.association.id);
    if (!deleted) return jsonResponse(404, { error: "Association not found" });
    return jsonResponse(200, { deleted: true, impact });
  } catch (err) {
    // #219: the soft delete gave up waiting on a pipeline transaction's row
    // locks. Retryable, so not a 500.
    if (isLockTimeout(err)) return jsonResponse(409, lockBusyBody("association"));
    const message = err instanceof Error ? err.message : "Unknown error";
    return jsonResponse(500, { error: message });
  }
};
