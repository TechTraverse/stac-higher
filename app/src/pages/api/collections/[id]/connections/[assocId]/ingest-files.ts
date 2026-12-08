/**
 * GET /api/collections/[id]/connections/[assocId]/ingest-files — an ingest
 * association's failed or dismissed files (#75): latest-version
 * `ingest_files` rows in one status, newest change first.
 *
 * Query: `status` = failed (default) | abandoned; `limit` 1..200 (50);
 * `cursor` from a previous page's `next_cursor`.
 * Response: `{ files, total, next_cursor }`.
 *
 * Access: member+ with association visibility (the deliveries read
 * pattern). Read-only: the verbs are `ingest-files/retry` and
 * `ingest-files/dismiss`.
 */
import type { APIRoute } from "astro";
import { jsonResponse } from "@/lib/http/response";
import { loadVisibleAssociation } from "@/lib/associations/access";
import {
  decodeCursor,
  LISTABLE_INGEST_STATUSES,
  listIngestFiles,
  type ListableIngestStatus,
} from "@/lib/associations/ingest-files";

const DEFAULT_LIMIT = 50;
const MAX_LIMIT = 200;

export const GET: APIRoute = async ({ params, locals, url }) => {
  try {
    const loaded = await loadVisibleAssociation(
      locals.auth,
      params.id,
      params.assocId,
      false,
    );
    if ("response" in loaded) return loaded.response;
    if (loaded.association.direction !== "ingest") {
      return jsonResponse(400, {
        error: "Ingest files apply to ingest associations only",
      });
    }

    const status = url.searchParams.get("status") ?? "failed";
    if (!(LISTABLE_INGEST_STATUSES as readonly string[]).includes(status)) {
      return jsonResponse(400, {
        error: `status must be one of: ${LISTABLE_INGEST_STATUSES.join(", ")}`,
      });
    }
    let limit = DEFAULT_LIMIT;
    const rawLimit = url.searchParams.get("limit");
    if (rawLimit !== null) {
      const parsed = Number(rawLimit);
      if (!Number.isInteger(parsed) || parsed < 1) {
        return jsonResponse(400, { error: "limit must be a positive integer" });
      }
      limit = Math.min(parsed, MAX_LIMIT);
    }
    const rawCursor = url.searchParams.get("cursor");
    const cursor = rawCursor === null ? null : decodeCursor(rawCursor);
    if (rawCursor !== null && cursor === null) {
      return jsonResponse(400, { error: "cursor is not valid" });
    }

    const listing = await listIngestFiles(
      loaded.association.id,
      status as ListableIngestStatus,
      { limit, cursor },
    );
    return jsonResponse(200, listing);
  } catch (err) {
    // Never the raw database text (#74).
    console.error(err instanceof Error ? err.message : "Unknown error");
    return jsonResponse(500, { error: "internal error" });
  }
};
