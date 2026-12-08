/**
 * #75: the `ingest_files.status` vocabulary, pinned by
 * tests/contract-fixtures/ingest-file-status.json and migration 034's CHECK.
 * Client-safe (no server imports): the failed-files panel reads it, and
 * `ingest-files.ts` writes the two operator moves. The pipeline's side is
 * `pipeline/ingest/repo.py` (`STATUS_*`, `STATUSES`).
 */
export type IngestFileStatus =
  | "seen"
  | "settled"
  | "fetching"
  | "stored"
  | "extracting"
  | "itemized"
  | "failed"
  | "abandoned";

/** Every status, in fixture order (the CHECK's order). */
export const INGEST_FILE_STATUSES: readonly IngestFileStatus[] = [
  "seen",
  "settled",
  "fetching",
  "stored",
  "extracting",
  "itemized",
  "failed",
  "abandoned",
];

/** The statuses the ingest_failed alert counts (once the budget is spent). */
export const ALERT_COUNTED_INGEST_STATUSES: readonly IngestFileStatus[] = ["failed"];

/** The two operator verbs on an association's failed files. */
export const INGEST_FILE_MOVES = {
  retry: { from: "failed", to: "settled" },
  dismiss: { from: "failed", to: "abandoned" },
} as const satisfies Record<string, { from: IngestFileStatus; to: IngestFileStatus }>;

export type IngestFileMove = keyof typeof INGEST_FILE_MOVES;
