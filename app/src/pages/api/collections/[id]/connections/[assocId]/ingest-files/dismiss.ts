/**
 * POST /api/collections/[id]/connections/[assocId]/ingest-files/dismiss (#75)
 * — dismiss an ingest association's failed files that will never succeed:
 * failed → abandoned, which nothing retries and no alert counts (a file
 * comes back only if its source bytes change). Body `{ "file_ids": [...] }`
 * or `{ "all": true }`; response `{ dismissed: n }`. Operator+, audited
 * `dismiss`. Ingest associations only (400); the association must be
 * enabled (409). See `lib/associations/ingest-files.ts`.
 */
import type { APIRoute } from "astro";
import { handleIngestFileMove } from "@/lib/associations/ingest-file-route";

export const POST: APIRoute = (context) => handleIngestFileMove(context, "dismiss");
