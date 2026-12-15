/**
 * #252: catalog changes the pipeline's dispatcher gave up on
 * (`stac_higher.dispatch_dead_letters`, migration 036), and the two operator
 * verbs on them. Server-only (database access).
 *
 * The PIPELINE writes the rows: when a change (an `item_events` row) drains
 * without being fully dispatched, the change, the reason and the parts still
 * owed are stored first. The app lists them and performs the two
 * user-initiated, audited transitions, each a guarded single statement on
 * OPEN rows of one collection:
 *
 * - replay:  sets the replay flag. The pipeline drains flagged rows on its
 *            next minute poll and handles the change again (a row the
 *            pipeline drains, never a direct call: ADR 0004). A replay that
 *            works resolves the row as `replayed`; one that fails again
 *            clears the flag and updates reason, error and attempts.
 * - dismiss: resolves the row as `dismissed`. Nothing replays it and the
 *            `dispatch_dead` alert stops counting it. Who dismissed it is in
 *            audit_log.
 *
 * A dismiss racing a replay the pipeline already claimed wins: the pipeline
 * resolves only rows that are still open, and a change that fails again
 * never reopens a dismissed row.
 *
 * The vocabulary is pinned by `tests/contract-fixtures/dispatch-dead-letters.json`
 * against the pipeline's constants and the migration's CHECK lists.
 */
import { z } from "zod";
import { query } from "@/lib/db/connection";
import { runMigrations } from "@/lib/db/migrate";

export const DEAD_LETTER_REASONS = ["bad_data", "retry_cap", "schema_error"] as const;
export type DeadLetterReason = (typeof DEAD_LETTER_REASONS)[number];

/** The parts of a change that were not dispatched; a null `parts` on a row
 * means the whole change. */
export const DEAD_LETTER_PARTS = ["process_runs", "deliveries", "cube_appends"] as const;
export type DeadLetterPart = (typeof DEAD_LETTER_PARTS)[number];

/** `dispatched`: the pipeline closed the row because the outbox event
 * itself completed after the row was written. */
export const DEAD_LETTER_RESOLUTIONS = ["replayed", "dismissed", "dispatched"] as const;
export type DeadLetterResolution = (typeof DEAD_LETTER_RESOLUTIONS)[number];

/** The two operator verbs, and the response key each count is returned under. */
export const DEAD_LETTER_MOVES = { replay: "requested", dismiss: "dismissed" } as const;
export type DeadLetterMove = keyof typeof DEAD_LETTER_MOVES;

export const LISTABLE_DEAD_LETTER_STATES = ["open", "resolved"] as const;
export type ListableDeadLetterState = (typeof LISTABLE_DEAD_LETTER_STATES)[number];

/** Cap on `ids` in one request. */
export const MAX_SELECTED_DEAD_LETTERS = 1000;

/** `{ ids: [...] }` or `{ all: true }`, exactly one. */
export const deadLetterSelectionSchema = z.union([
  z
    .object({
      ids: z.array(z.string().uuid()).min(1).max(MAX_SELECTED_DEAD_LETTERS),
    })
    .strict(),
  z.object({ all: z.literal(true) }).strict(),
]);
export type DeadLetterSelection = z.infer<typeof deadLetterSelectionSchema>;

export interface ApiDeadLetter {
  id: string;
  /** The `item_events.id` the row came from. */
  event_id: string;
  collection_id: string;
  item_id: string;
  op: "insert" | "update" | "delete";
  occurred_at: string | null;
  /** Null = the whole change is owed. */
  parts: DeadLetterPart[] | null;
  reason: DeadLetterReason;
  /** The exception class (and SQLSTATE); never a traceback. */
  error: string | null;
  attempts: number;
  first_failed_at: string;
  last_failed_at: string;
  replay_requested_at: string | null;
  replay_requested_by: string | null;
  resolved_at: string | null;
  resolution: DeadLetterResolution | null;
}

export interface DeadLetterListing {
  dead_letters: ApiDeadLetter[];
  /** Rows of the collection in this state. */
  total: number;
}

interface DeadLetterRow {
  id: string;
  event_id: string | number;
  collection_id: string;
  item_id: string;
  op: ApiDeadLetter["op"];
  occurred_at: Date | string | null;
  parts: DeadLetterPart[] | null;
  reason: DeadLetterReason;
  error: string | null;
  attempts: number;
  first_failed_at: Date | string;
  last_failed_at: Date | string;
  replay_requested_at: Date | string | null;
  replay_requested_by: string | null;
  resolved_at: Date | string | null;
  resolution: DeadLetterResolution | null;
}

const COLUMNS =
  "d.id, d.event_id, d.collection_id, d.item_id, d.op, d.occurred_at, d.parts, " +
  "d.reason, d.error, d.attempts, d.first_failed_at, d.last_failed_at, " +
  "d.replay_requested_at, d.replay_requested_by, d.resolved_at, d.resolution";

function iso(value: Date | string | null): string | null {
  if (value === null) return null;
  return value instanceof Date ? value.toISOString() : String(value);
}

function toApi(row: DeadLetterRow): ApiDeadLetter {
  return {
    id: row.id,
    event_id: String(row.event_id),
    collection_id: row.collection_id,
    item_id: row.item_id,
    op: row.op,
    occurred_at: iso(row.occurred_at),
    parts: row.parts,
    reason: row.reason,
    error: row.error,
    attempts: Number(row.attempts),
    first_failed_at: iso(row.first_failed_at) ?? "",
    last_failed_at: iso(row.last_failed_at) ?? "",
    replay_requested_at: iso(row.replay_requested_at),
    replay_requested_by: row.replay_requested_by,
    resolved_at: iso(row.resolved_at),
    resolution: row.resolution,
  };
}

const STATE_FILTER: Record<ListableDeadLetterState, string> = {
  open: "d.resolved_at IS NULL",
  resolved: "d.resolved_at IS NOT NULL",
};

/** A collection's given-up changes in one state, latest failure first. */
export async function listDeadLetters(
  collectionId: string,
  state: ListableDeadLetterState,
  opts: { limit?: number } = {},
): Promise<DeadLetterListing> {
  await runMigrations();
  const where = `d.collection_id = $1 AND ${STATE_FILTER[state]}`;
  const [page, count] = await Promise.all([
    query<DeadLetterRow>(
      `SELECT ${COLUMNS}
         FROM stac_higher.dispatch_dead_letters d
        WHERE ${where}
        ORDER BY d.last_failed_at DESC, d.id DESC
        LIMIT $2`,
      [collectionId, opts.limit ?? 50],
    ),
    query<{ total: string }>(
      `SELECT count(*)::text AS total
         FROM stac_higher.dispatch_dead_letters d
        WHERE ${where}`,
      [collectionId],
    ),
  ]);
  return {
    dead_letters: page.rows.map(toApi),
    total: Number(count.rows[0]?.total ?? 0),
  };
}

/** Apply `move` to the selected OPEN rows of the collection; returns how many
 * changed. Rows that are resolved, in another collection or (for replay)
 * already flagged are skipped, not errors. `actor` is stored on a replay
 * request; a dismiss leaves it to audit_log. */
export async function moveDeadLetters(
  collectionId: string,
  move: DeadLetterMove,
  selection: DeadLetterSelection,
  actor: string,
): Promise<number> {
  await runMigrations();
  const params: unknown[] = [collectionId];
  let only = "";
  if ("ids" in selection) {
    params.push(selection.ids);
    only = `AND d.id = ANY($2::uuid[])`;
  }
  let sql: string;
  if (move === "replay") {
    params.push(actor);
    sql = `UPDATE stac_higher.dispatch_dead_letters d
              SET replay_requested_at = now(),
                  replay_requested_by = $${params.length},
                  replay_claimed_at = NULL
            WHERE d.collection_id = $1
              AND d.resolved_at IS NULL
              AND d.replay_requested_at IS NULL
              ${only}
            RETURNING d.id`;
  } else {
    sql = `UPDATE stac_higher.dispatch_dead_letters d
              SET resolved_at = now(),
                  resolution = 'dismissed',
                  replay_requested_at = NULL,
                  replay_requested_by = NULL,
                  replay_claimed_at = NULL
            WHERE d.collection_id = $1
              AND d.resolved_at IS NULL
              ${only}
            RETURNING d.id`;
  }
  const result = await query<{ id: string }>(sql, params);
  return result.rowCount ?? result.rows.length;
}
