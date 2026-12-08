/**
 * POST /api/collections/[id]/connections/[assocId]/ingest-files/retry (#75)
 * — retry an ingest association's failed files: failed → settled, with a
 * fresh retry budget, so the next poll re-drives them. Body
 * `{ "file_ids": [...] }` or `{ "all": true }`; response `{ retried: n }`.
 * Operator+, audited `retry`. Ingest associations only (400); the
 * association must be enabled (409). See `lib/associations/ingest-files.ts`.
 */
import type { APIRoute } from "astro";
import { handleIngestFileMove } from "@/lib/associations/ingest-file-route";

export const POST: APIRoute = (context) => handleIngestFileMove(context, "retry");
