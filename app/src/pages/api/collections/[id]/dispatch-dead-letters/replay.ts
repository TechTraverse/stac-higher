/**
 * POST /api/collections/[id]/dispatch-dead-letters/replay (#252) — ask the
 * pipeline to handle given-up catalog changes again. Body
 * `{ "ids": [...] }` or `{ "all": true }`; response `{ requested: n }`.
 * Operator+, audited `replay`. Flags open rows; the pipeline drains them on
 * its next minute poll. See `lib/dispatch/dead-letters.ts`.
 */
import type { APIRoute } from "astro";
import { handleDeadLetterMove } from "@/lib/dispatch/dead-letter-route";

export const POST: APIRoute = (context) => handleDeadLetterMove(context, "replay");
