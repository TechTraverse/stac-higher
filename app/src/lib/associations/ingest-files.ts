/**
 * #75: an ingest association's failed files, and the two operator verbs on
 * them. Server-only (database access); the vocabulary is `ingest-status.ts`.
 *
 * Files whose retry budget is spent (`INGEST_MAX_RETRIES`, pipeline side)
 * have no other way out: the failed-retry sweep stops at the cap, and
 * discover retries a failed file only when its bytes change. Both verbs flip
 * rows in place and the pipeline picks them up (the `redeliver` pattern,
 * ADR 0004), on LATEST-version rows only: an older version superseded by a
 * newer one is history, the same rule the ingest_failed alert uses.
 *
 * - retry:   failed → settled, with a fresh budget, no stale reason and no
 *            stale extractor-run stamp (a later fetch failure must not keep a
 *            dead extractor run's process_failed alert firing). The normal
 *            GROUP → FETCH → ITEMIZE chain re-drives it on the next poll,
 *            exactly where the failed-retry sweep would put it.
 * - dismiss: failed → abandoned. Nothing retries it and no alert counts it;
 *            discover starts a new version only if the source bytes change.
 *            The failure reason is kept; who dismissed it is in audit_log.
 *
 * Only the pipeline's failed-retry sweep also moves `failed` rows, and it
 * moves them to `settled`, so a race with a retry is a no-op and a race with
 * a dismiss leaves the file being retried (the row is no longer `failed`
 * when the second statement runs).
 */
import { z } from "zod";
import { query } from "@/lib/db/connection";
import { runMigrations } from "@/lib/db/migrate";
import {
  INGEST_FILE_MOVES,
  type IngestFileMove,
  type IngestFileStatus,
} from "./ingest-status";

/** The statuses the failed-files panel lists. */
export const LISTABLE_INGEST_STATUSES = ["failed", "abandoned"] as const;
export type ListableIngestStatus = (typeof LISTABLE_INGEST_STATUSES)[number];

/** Cap on `file_ids` in one request (the panel pages 50 at a time). */
export const MAX_SELECTED_FILES = 1000;

/** `{ file_ids: [...] }` or `{ all: true }`, exactly one. */
export const ingestFileSelectionSchema = z.union([
  z
    .object({
      file_ids: z.array(z.string().uuid()).min(1).max(MAX_SELECTED_FILES),
    })
    .strict(),
  z.object({ all: z.literal(true) }).strict(),
]);
export type IngestFileSelection = z.infer<typeof ingestFileSelectionSchema>;

export interface ApiIngestFile {
  id: string;
  source_path: string;
  version: number;
  status: IngestFileStatus;
  retries: number;
  reason: string | null;
  updated_at: string;
  /** The extractor run that last handled the file, if any. */
  extract_run_id: string | null;
}

export interface IngestFileListing {
  files: ApiIngestFile[];
  /** Latest-version files of the association in this status. */
  total: number;
  /** Pass back as `cursor` for the next page; null on the last page. */
  next_cursor: string | null;
}

interface IngestFileRow {
  id: string;
  source_path: string;
  version: number;
  status: IngestFileStatus;
  retries: number;
  reason: string | null;
  updated_at: Date | string;
  extract_run_id: string | null;
  /** updated_at at full (microsecond) precision, for the keyset cursor. */
  cursor_ts: string;
}

const COLUMNS =
  "f.id, f.source_path, f.version, f.status, f.retries, f.reason, f.updated_at, f.extract_run_id";

/** A JS Date keeps milliseconds; the column keeps microseconds. A cursor
 * built from the Date sorts before every row sharing its millisecond, so the
 * next page would skip them. Postgres formats the cursor's timestamp. */
const CURSOR_TS = `to_char(f.updated_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS cursor_ts`;

/** `f` is the latest version of its (association, source_path). */
const LATEST_VERSION = `NOT EXISTS (
  SELECT 1 FROM stac_higher.ingest_files n
   WHERE n.association_id = f.association_id
     AND n.source_path = f.source_path
     AND n.version > f.version)`;

function iso(value: Date | string): string {
  return value instanceof Date ? value.toISOString() : String(value);
}

function toApi(row: IngestFileRow): ApiIngestFile {
  return {
    id: row.id,
    source_path: row.source_path,
    version: Number(row.version),
    status: row.status,
    retries: Number(row.retries),
    reason: row.reason,
    updated_at: iso(row.updated_at),
    extract_run_id: row.extract_run_id,
  };
}

/** An opaque keyset cursor over (updated_at DESC, id DESC). */
export function encodeCursor(updatedAt: string, id: string): string {
  return Buffer.from(JSON.stringify([updatedAt, id])).toString("base64url");
}

/** The decoded cursor, or null when it is not one of ours. */
export function decodeCursor(cursor: string): { updatedAt: string; id: string } | null {
  try {
    const parsed: unknown = JSON.parse(Buffer.from(cursor, "base64url").toString("utf8"));
    if (
      Array.isArray(parsed) &&
      parsed.length === 2 &&
      typeof parsed[0] === "string" &&
      !Number.isNaN(Date.parse(parsed[0])) &&
      typeof parsed[1] === "string" &&
      z.string().uuid().safeParse(parsed[1]).success
    ) {
      return { updatedAt: parsed[0], id: parsed[1] };
    }
  } catch {
    // fall through
  }
  return null;
}

export async function listIngestFiles(
  associationId: string,
  status: ListableIngestStatus,
  opts: { limit?: number; cursor?: { updatedAt: string; id: string } | null } = {},
): Promise<IngestFileListing> {
  await runMigrations();
  const limit = opts.limit ?? 50;
  const params: unknown[] = [associationId, status];
  let after = "";
  if (opts.cursor) {
    params.push(opts.cursor.updatedAt, opts.cursor.id);
    after = `AND (f.updated_at, f.id) < ($3::timestamptz, $4::uuid)`;
  }
  params.push(limit + 1);
  const [page, count] = await Promise.all([
    query<IngestFileRow>(
      `SELECT ${COLUMNS}, ${CURSOR_TS}
         FROM stac_higher.ingest_files f
        WHERE f.association_id = $1 AND f.status = $2 AND ${LATEST_VERSION}
          ${after}
        ORDER BY f.updated_at DESC, f.id DESC
        LIMIT $${params.length}`,
      params,
    ),
    query<{ total: string }>(
      `SELECT count(*)::text AS total
         FROM stac_higher.ingest_files f
        WHERE f.association_id = $1 AND f.status = $2 AND ${LATEST_VERSION}`,
      [associationId, status],
    ),
  ]);
  const hasMore = page.rows.length > limit;
  const rows = hasMore ? page.rows.slice(0, limit) : page.rows;
  const last = rows.at(-1);
  return {
    files: rows.map(toApi),
    total: Number(count.rows[0]?.total ?? 0),
    next_cursor: hasMore && last ? encodeCursor(last.cursor_ts, last.id) : null,
  };
}

/** Apply `move` to the selected latest-version failed files; returns how
 * many moved. Files not failed (or not latest) are skipped, not errors. */
export async function moveFailedFiles(
  associationId: string,
  move: IngestFileMove,
  selection: IngestFileSelection,
): Promise<number> {
  await runMigrations();
  const { from, to } = INGEST_FILE_MOVES[move];
  const fresh = move === "retry";
  const params: unknown[] = [associationId, from, to, fresh];
  let only = "";
  if ("file_ids" in selection) {
    params.push(selection.file_ids);
    only = `AND f.id = ANY($5::uuid[])`;
  }
  const result = await query<{ id: string }>(
    `UPDATE stac_higher.ingest_files f
        SET status = $3,
            retries = CASE WHEN $4 THEN 0 ELSE f.retries END,
            reason = CASE WHEN $4 THEN NULL ELSE f.reason END,
            extract_run_id = CASE WHEN $4 THEN NULL ELSE f.extract_run_id END,
            updated_at = now()
      WHERE f.association_id = $1 AND f.status = $2 AND ${LATEST_VERSION}
        ${only}
      RETURNING f.id`,
    params,
  );
  return result.rowCount ?? result.rows.length;
}
