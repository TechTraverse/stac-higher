/**
 * #252: the shared body of the routes on a collection's given-up catalog
 * changes (`dispatch-dead-letters`, `.../replay`, `.../dismiss`). The verbs
 * are operator+ (the middleware guard role-checks and audits them as
 * `replay` / `dismiss` against the collection); the group rule is the
 * collection's (`canManageCollection`), enforced here, and a collection
 * outside the caller's groups is a 404.
 */
import type { APIContext } from "astro";
import type { AuthContext, CanonicalIdentity } from "@/lib/auth/types";
import { authzError } from "@/lib/authz/guard";
import { canMutate } from "@/lib/authz/permissions";
import { canManageCollection } from "@/lib/associations/access";
import { jsonResponse } from "@/lib/http/response";
import {
  DEAD_LETTER_MOVES,
  deadLetterSelectionSchema,
  moveDeadLetters,
  type DeadLetterMove,
} from "./dead-letters";

/** 401 / 403 / 404 preamble shared by the list and the verbs. */
export async function loadDeadLetterCollection(
  auth: AuthContext | undefined,
  collectionId: string | undefined,
  requireOperator: boolean,
): Promise<{ identity: CanonicalIdentity; collectionId: string } | { response: Response }> {
  if (!auth?.authenticated) {
    return {
      response: authzError(401, "unauthenticated", "Authentication required for this action"),
    };
  }
  if (requireOperator && !canMutate(auth.identity)) {
    return {
      response: authzError(403, "forbidden", "This action requires the operator or admin role"),
    };
  }
  if (!collectionId || !(await canManageCollection(auth.identity, collectionId))) {
    return { response: jsonResponse(404, { error: "Collection not found" }) };
  }
  return { identity: auth.identity, collectionId };
}

export async function handleDeadLetterMove(
  { params, locals, request }: APIContext,
  move: DeadLetterMove,
): Promise<Response> {
  try {
    const loaded = await loadDeadLetterCollection(locals.auth, params.id, true);
    if ("response" in loaded) return loaded.response;

    let body: unknown;
    try {
      body = await request.json();
    } catch {
      return jsonResponse(400, { error: "Body must be JSON" });
    }
    const parsed = deadLetterSelectionSchema.safeParse(body);
    if (!parsed.success) {
      return jsonResponse(400, {
        error: 'Body must be { "ids": [uuid, ...] } or { "all": true }',
      });
    }

    const moved = await moveDeadLetters(
      loaded.collectionId,
      move,
      parsed.data,
      loaded.identity.sub,
    );
    return jsonResponse(200, { [DEAD_LETTER_MOVES[move]]: moved });
  } catch (err) {
    // Never the raw database text (#74).
    console.error(err instanceof Error ? err.message : "Unknown error");
    return jsonResponse(500, { error: "internal error" });
  }
}
