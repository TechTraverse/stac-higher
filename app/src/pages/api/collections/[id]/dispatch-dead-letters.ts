/**
 * GET /api/collections/[id]/dispatch-dead-letters — the catalog changes of
 * this collection that the pipeline's dispatcher gave up on (#252): rows of
 * `stac_higher.dispatch_dead_letters`, latest failure first.
 *
 * Query: `state` = open (default) | resolved; `limit` 1..200 (50).
 * Response: `{ dead_letters, total }`.
 *
 * Access: member+ under the collection's group rule (outside the caller's
 * groups is a 404). Read-only: the verbs are `dispatch-dead-letters/replay`
 * and `dispatch-dead-letters/dismiss`.
 */
import type { APIRoute } from "astro";
import { jsonResponse } from "@/lib/http/response";
import { loadDeadLetterCollection } from "@/lib/dispatch/dead-letter-route";
import {
  LISTABLE_DEAD_LETTER_STATES,
  listDeadLetters,
  type ListableDeadLetterState,
} from "@/lib/dispatch/dead-letters";

const DEFAULT_LIMIT = 50;
const MAX_LIMIT = 200;

export const GET: APIRoute = async ({ params, locals, url }) => {
  try {
    const loaded = await loadDeadLetterCollection(locals.auth, params.id, false);
    if ("response" in loaded) return loaded.response;

    const state = url.searchParams.get("state") ?? "open";
    if (!(LISTABLE_DEAD_LETTER_STATES as readonly string[]).includes(state)) {
      return jsonResponse(400, {
        error: `state must be one of: ${LISTABLE_DEAD_LETTER_STATES.join(", ")}`,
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

    const listing = await listDeadLetters(
      loaded.collectionId,
      state as ListableDeadLetterState,
      { limit },
    );
    return jsonResponse(200, listing);
  } catch (err) {
    // Never the raw database text (#74).
    console.error(err instanceof Error ? err.message : "Unknown error");
    return jsonResponse(500, { error: "internal error" });
  }
};
