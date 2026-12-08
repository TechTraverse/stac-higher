/**
 * collection_connections persistence (ROADMAP §5, §6.1 — Phase 4 ingest slice).
 *
 * The app owns this DDL and writes ingest associations here; the pipeline reads
 * them (and writes the separate ingest_files ledger). Reads LEFT JOIN the
 * parent connection so the API can surface the connection's name/protocol/
 * health and — critically — its `group_id`, which is the access boundary
 * (`lib/associations/access.ts`).
 *
 * `flow_stats` is pipeline-written telemetry; this module never writes it, so a
 * user edit never clobbers it. `updated_at` is maintained app-side (like
 * connections) so pipeline flow-stat writes don't masquerade as user edits.
 */
import { bulkRead, withBulkWrite } from "@/lib/db/bulk";
import { query } from "@/lib/db/connection";
import { runMigrations } from "@/lib/db/migrate";
import type { ConnectionProtocol } from "@/lib/connections/schemas";
import type {
  AssociationDirection,
  DeliveryConfig,
  Expectation,
  IngestConfig,
} from "./schemas";

/**
 * Columns shared by every association read. Joined connection fields carry a
 * `connection_` prefix; `connection_group_id` is selected for access checks and
 * is NOT part of the client-facing shape (stripped in `toApiAssociation`).
 */
const ASSOCIATION_COLUMNS = `
  cc.id, cc.collection_id, cc.connection_id, cc.direction,
  cc.enabled, cc.config, cc.expectation, cc.flow_stats,
  cc.created_by, cc.created_at, cc.updated_at,
  c.name AS connection_name,
  c.protocol AS connection_protocol,
  c.status AS connection_status,
  c.group_id AS connection_group_id
`;

interface AssociationRow {
  id: string;
  collection_id: string;
  connection_id: string;
  direction: AssociationDirection;
  enabled: boolean;
  config: Record<string, unknown>;
  expectation: Record<string, unknown> | null;
  flow_stats: Record<string, unknown>;
  created_by: string;
  created_at: Date | string;
  updated_at: Date | string;
  connection_name: string | null;
  connection_protocol: ConnectionProtocol | null;
  connection_status: "unverified" | "ok" | "error" | null;
  connection_group_id: string | null;
}

export interface ApiAssociation {
  id: string;
  collection_id: string;
  connection_id: string;
  direction: AssociationDirection;
  enabled: boolean;
  config: Record<string, unknown>;
  expectation: Record<string, unknown> | null;
  /** Pipeline-written telemetry (files/bytes/last_activity_at/latency). */
  flow_stats: Record<string, unknown>;
  created_by: string;
  created_at: string;
  updated_at: string;
  /** Denormalized from the parent connection for display. */
  connection: {
    name: string | null;
    protocol: ConnectionProtocol | null;
    status: "unverified" | "ok" | "error" | null;
  };
}

/**
 * Access-bearing view: the client shape plus the owning connection's group_id.
 * Returned by the loader in `access.ts`; routes strip it via `toApiAssociation`
 * before responding so group ids never leak in the API surface.
 */
export interface AssociationWithGroup extends ApiAssociation {
  connectionGroupId: string | null;
}

export function iso(value: Date | string): string;
export function iso(value: Date | string | null): string | null;
export function iso(value: Date | string | null): string | null {
  if (value === null) return null;
  return value instanceof Date ? value.toISOString() : String(value);
}

function toAssociationWithGroup(row: AssociationRow): AssociationWithGroup {
  return {
    id: row.id,
    collection_id: row.collection_id,
    connection_id: row.connection_id,
    direction: row.direction,
    enabled: row.enabled,
    config: row.config,
    expectation: row.expectation,
    flow_stats: row.flow_stats,
    created_by: row.created_by,
    created_at: iso(row.created_at),
    updated_at: iso(row.updated_at),
    connection: {
      name: row.connection_name,
      protocol: row.connection_protocol,
      status: row.connection_status,
    },
    connectionGroupId: row.connection_group_id,
  };
}

/** Drop the access-only field to get the client-facing shape. */
export function toApiAssociation(row: AssociationWithGroup): ApiAssociation {
  const { connectionGroupId: _drop, ...api } = row;
  return api;
}

export async function listAssociations(
  collectionId: string,
): Promise<AssociationWithGroup[]> {
  await runMigrations();
  const result = await query<AssociationRow>(
    `SELECT ${ASSOCIATION_COLUMNS}
       FROM stac_higher.collection_connections cc
       LEFT JOIN stac_higher.connections c ON c.id = cc.connection_id
      WHERE cc.collection_id = $1 AND cc.deleted_at IS NULL
      ORDER BY cc.created_at DESC`,
    [collectionId],
  );
  return result.rows.map(toAssociationWithGroup);
}

/**
 * Every non-deleted association visible to the caller, across ALL collections
 * (`groups = null` for admin) — the /monitoring flows feed (M2-D). Scoped by
 * the owning connection's group, like the connections list.
 */
export async function listAssociationsForGroups(
  groups: string[] | null,
): Promise<AssociationWithGroup[]> {
  await runMigrations();
  const params: unknown[] = [];
  let groupClause = "";
  if (groups !== null) {
    params.push(groups);
    groupClause = ` AND c.group_id = ANY($1::text[])`;
  }
  const result = await query<AssociationRow>(
    `SELECT ${ASSOCIATION_COLUMNS}
       FROM stac_higher.collection_connections cc
       LEFT JOIN stac_higher.connections c ON c.id = cc.connection_id
      WHERE cc.deleted_at IS NULL${groupClause}
      ORDER BY cc.collection_id, cc.created_at DESC`,
    params,
  );
  return result.rows.map(toAssociationWithGroup);
}

export async function getAssociation(
  id: string,
): Promise<AssociationWithGroup | null> {
  await runMigrations();
  const result = await query<AssociationRow>(
    `SELECT ${ASSOCIATION_COLUMNS}
       FROM stac_higher.collection_connections cc
       LEFT JOIN stac_higher.connections c ON c.id = cc.connection_id
      WHERE cc.id = $1 AND cc.deleted_at IS NULL`,
    [id],
  );
  return result.rows[0] ? toAssociationWithGroup(result.rows[0]) : null;
}

export interface CreateAssociationInput {
  collectionId: string;
  connectionId: string;
  direction: AssociationDirection;
  enabled: boolean;
  config: IngestConfig | DeliveryConfig;
  expectation: Expectation | null;
  createdBy: string;
}

/** Raised when the (collection, connection, direction) pair already exists. */
export class DuplicateAssociationError extends Error {
  constructor() {
    super("This connection is already associated with the collection");
    this.name = "DuplicateAssociationError";
  }
}

function isUniqueViolation(err: unknown): boolean {
  return (
    typeof err === "object" &&
    err !== null &&
    (err as { code?: unknown }).code === "23505"
  );
}

export async function createAssociation(
  input: CreateAssociationInput,
): Promise<AssociationWithGroup> {
  await runMigrations();
  let inserted;
  try {
    inserted = await query<{ id: string }>(
      `INSERT INTO stac_higher.collection_connections
         (collection_id, connection_id, direction, enabled, config, expectation, created_by)
       VALUES ($1, $2, $3, $4, $5, $6, $7)
       RETURNING id`,
      [
        input.collectionId,
        input.connectionId,
        input.direction,
        input.enabled,
        JSON.stringify(input.config),
        input.expectation === null ? null : JSON.stringify(input.expectation),
        input.createdBy,
      ],
    );
  } catch (err) {
    if (isUniqueViolation(err)) throw new DuplicateAssociationError();
    throw err;
  }
  // Re-read through the join so the response carries the connection fields.
  const created = await getAssociation(inserted.rows[0].id);
  if (!created) throw new Error("Association vanished immediately after insert");
  return created;
}

export interface UpdateAssociationInput {
  enabled?: boolean;
  config?: IngestConfig | DeliveryConfig;
  expectation?: Expectation | null;
}

export async function updateAssociation(
  id: string,
  patch: UpdateAssociationInput,
): Promise<AssociationWithGroup | null> {
  await runMigrations();
  const sets: string[] = [];
  const params: unknown[] = [];
  const set = (fragment: string, value: unknown) => {
    params.push(value);
    sets.push(fragment.replace("?", `$${params.length}`));
  };

  if (patch.enabled !== undefined) set("enabled = ?", patch.enabled);
  if (patch.config !== undefined) set("config = ?", JSON.stringify(patch.config));
  if (patch.expectation !== undefined) {
    set(
      "expectation = ?",
      patch.expectation === null ? null : JSON.stringify(patch.expectation),
    );
  }
  if (sets.length === 0) return getAssociation(id);
  sets.push("updated_at = now()");

  params.push(id);
  const result = await query<{ id: string }>(
    `UPDATE stac_higher.collection_connections
        SET ${sets.join(", ")}
      WHERE id = $${params.length} AND deleted_at IS NULL
      RETURNING id`,
    params,
  );
  if (!result.rows[0]) return null;
  return getAssociation(id);
}

/**
 * Soft-delete (ADR 0009, reference semantics settled by ADR 0011): the
 * association leaves every listing/read; its ingest_files and delivery_log
 * history rows are retained as provenance. Reference-backed items ingested
 * through it are REMOVED from the catalog — the same "unmanaged dead links"
 * rationale as connection delete: with the flow gone there is no update path
 * and no source guarantee. (Reference items store no canonical bytes, so
 * there is nothing to GC.) The delete dialog's impact preview counts them.
 */
export async function deleteAssociation(id: string): Promise<boolean> {
  await runMigrations();

  // Remove reference-backed items BEFORE the soft-delete, mirroring
  // connections/deletion.ts: a crash mid-way leaves the association live and
  // the operation retryable — never soft-deleted-but-still-served items.
  // Per-item and failure-tolerant (item already gone / pgstac-less dev DB).
  // Bulk bounds (#219): on a large association the scan and the ledger
  // UPDATE below can outrun the pool's 30 s default, as connection delete's
  // do. A row lock held past BULK_LOCK_TIMEOUT rejects with
  // `isLockTimeout(err)`; the delete can be retried.
  const refs = await bulkRead<{ collection_id: string; item_id: string }>(
    `SELECT DISTINCT cc.collection_id, f.item_id
       FROM stac_higher.ingest_files f
       JOIN stac_higher.collection_connections cc ON cc.id = f.association_id
      WHERE f.association_id = $1
        AND f.item_id IS NOT NULL
        AND f.source_href IS NOT NULL
        AND f.reference_removed_at IS NULL`,
    [id],
  );
  for (const row of refs.rows) {
    try {
      await query(`SELECT pgstac.delete_item($1, $2)`, [
        row.item_id,
        row.collection_id,
      ]);
    } catch (err) {
      console.warn(
        `[associations] pgstac.delete_item failed for ${row.collection_id}/${row.item_id}:`,
        err instanceof Error ? err.message : err,
      );
    }
  }

  return withBulkWrite(async (client) => {
    await client.query(
      `UPDATE stac_higher.ingest_files
          SET reference_removed_at = now()
        WHERE association_id = $1
          AND item_id IS NOT NULL
          AND source_href IS NOT NULL
          AND reference_removed_at IS NULL`,
      [id],
    );
    const result = await client.query(
      `UPDATE stac_higher.collection_connections
          SET deleted_at = now(), updated_at = now()
        WHERE id = $1 AND deleted_at IS NULL`,
      [id],
    );
    return (result.rowCount ?? 0) > 0;
  });
}

/** Counted blast radius for the association delete dialog (ADR 0009). */
export interface AssociationDeleteImpact {
  /** Provenance rows RETAINED (never deleted). */
  history: { ingest_files: number; delivery_log: number };
  /** Reference-backed items REMOVED from the catalog on delete (ADR 0011). */
  reference_items: number;
}

export async function associationDeleteImpact(
  id: string,
): Promise<AssociationDeleteImpact> {
  await runMigrations();
  // Scans every ingest_files row of the association: bulkRead (#219).
  const result = await bulkRead<{
    ingest_files: string;
    delivery_log: string;
    reference_items: string;
  }>(
    `SELECT
       (SELECT count(*) FROM stac_higher.ingest_files
         WHERE association_id = $1)::text AS ingest_files,
       (SELECT count(*) FROM stac_higher.delivery_log
         WHERE association_id = $1)::text AS delivery_log,
       (SELECT count(DISTINCT item_id) FROM stac_higher.ingest_files
         WHERE association_id = $1
           AND item_id IS NOT NULL
           AND source_href IS NOT NULL
           AND reference_removed_at IS NULL)::text AS reference_items`,
    [id],
  );
  const row = result.rows[0];
  return {
    history: {
      ingest_files: Number(row?.ingest_files ?? 0),
      delivery_log: Number(row?.delivery_log ?? 0),
    },
    reference_items: Number(row?.reference_items ?? 0),
  };
}

/** How many live ingest associations name this process as their extractor
 * (GOES spec §6.1). Read before soft-deleting an extractor: a dangling
 * reference would fail every file of those associations at ITEMIZE. */
export async function countAssociationsUsingExtractor(
  processId: string,
): Promise<number> {
  await runMigrations();
  const result = await query<{ n: string }>(
    `SELECT count(*)::text AS n
       FROM stac_higher.collection_connections
      WHERE deleted_at IS NULL AND direction = 'ingest'
        AND config->'metadata'->>'strategy' = 'extractor'
        AND config->'metadata'->'extractor'->>'process_id' = $1`,
    [processId],
  );
  return Number(result.rows[0]?.n ?? 0);
}
