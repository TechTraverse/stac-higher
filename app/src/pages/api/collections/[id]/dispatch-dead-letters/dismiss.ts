/**
 * POST /api/collections/[id]/dispatch-dead-letters/dismiss (#252) — close
 * given-up catalog changes without replaying them. Body `{ "ids": [...] }`
 * or `{ "all": true }`; response `{ dismissed: n }`. Operator+, audited
 * `dismiss`. See `lib/dispatch/dead-letters.ts`.
 */
import type { APIRoute } from "astro";
import { handleDeadLetterMove } from "@/lib/dispatch/dead-letter-route";

export const POST: APIRoute = (context) => handleDeadLetterMove(context, "dismiss");
