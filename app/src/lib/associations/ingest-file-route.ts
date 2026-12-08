/**
 * #75: the shared body of the two verb routes on an ingest association's
 * failed files (`ingest-files/retry`, `ingest-files/dismiss`). Each is
 * operator+ (the middleware guard role-checks and audits it as `retry` /
 * `dismiss` against the association); group ownership is enforced here, as
 * every association route does (outside the caller's groups is a 404).
 */
import type { APIContext } from "astro";
import { jsonResponse } from "@/lib/http/response";
import { loadVisibleAssociation } from "@/lib/associations/access";
import {
  ingestFileSelectionSchema,
  moveFailedFiles,
} from "@/lib/associations/ingest-files";
import type { IngestFileMove } from "@/lib/associations/ingest-status";

const COUNT_KEY: Record<IngestFileMove, string> = {
  retry: "retried",
  dismiss: "dismissed",
};

export async function handleIngestFileMove(
  { params, locals, request }: APIContext,
  move: IngestFileMove,
): Promise<Response> {
  try {
    const loaded = await loadVisibleAssociation(
      locals.auth,
      params.id,
      params.assocId,
      true,
    );
    if ("response" in loaded) return loaded.response;
    if (loaded.association.direction !== "ingest") {
      return jsonResponse(400, {
        error: "This applies to ingest associations only",
      });
    }
    if (!loaded.association.enabled) {
      // A disabled association is not polled, so a retry would sit still,
      // and its failures raise no alert to clear.
      return jsonResponse(409, {
        error: `Enable the association before you ${move} its files`,
      });
    }

    let body: unknown;
    try {
      body = await request.json();
    } catch {
      return jsonResponse(400, { error: "Body must be JSON" });
    }
    const parsed = ingestFileSelectionSchema.safeParse(body);
    if (!parsed.success) {
      return jsonResponse(400, {
        error: 'Body must be { "file_ids": [uuid, ...] } or { "all": true }',
      });
    }

    const moved = await moveFailedFiles(loaded.association.id, move, parsed.data);
    return jsonResponse(200, { [COUNT_KEY[move]]: moved });
  } catch (err) {
    // Never the raw database text (#74).
    console.error(err instanceof Error ? err.message : "Unknown error");
    return jsonResponse(500, { error: "internal error" });
  }
}
