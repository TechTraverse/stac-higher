/**
 * Client functions for the `/api/collections/[id]/connections` surface
 * (Phase 4). All requests are same-origin JSON. Errors surface the guard shape
 * `{error, code}` as an `AssociationApiError` with `.status`/`.code` attached.
 */
import type {
  Association,
  Backfill,
  Delivery,
  DeliveryListing,
  IngestFileListing,
  IngestFileSelection,
  ListableIngestStatus,
} from "./types";
import type { IngestFileMove } from "./ingest-status";
import type {
  AssociationCreatePayload,
  AssociationUpdatePayload,
} from "./schemas";

export class AssociationApiError extends Error {
  code?: string;
  status: number;
  constructor(message: string, status: number, code?: string) {
    super(message);
    this.name = "AssociationApiError";
    this.status = status;
    this.code = code;
  }
}

async function associationFetch<T>(
  collectionId: string,
  path: string,
  options: RequestInit = {},
): Promise<T> {
  const base = `/api/collections/${encodeURIComponent(collectionId)}/connections`;
  const res = await fetch(`${base}${path}`, {
    credentials: "same-origin",
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...options.headers,
    },
  });

  if (!res.ok) {
    const body = await res.json().catch(() => ({}) as Record<string, unknown>);
    const message =
      (typeof body.error === "string" && body.error) ||
      `Request failed: ${res.status}`;
    const code = typeof body.code === "string" ? body.code : undefined;
    throw new AssociationApiError(message, res.status, code);
  }

  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

export async function listAssociations(
  collectionId: string,
): Promise<Association[]> {
  const data = await associationFetch<{ associations: Association[] }>(
    collectionId,
    "",
  );
  return data.associations;
}

export async function createAssociation(
  collectionId: string,
  input: AssociationCreatePayload,
): Promise<Association> {
  return associationFetch<Association>(collectionId, "", {
    method: "POST",
    body: JSON.stringify(input),
  });
}

export async function updateAssociation(
  collectionId: string,
  id: string,
  input: AssociationUpdatePayload,
): Promise<Association> {
  return associationFetch<Association>(
    collectionId,
    `/${encodeURIComponent(id)}`,
    { method: "PUT", body: JSON.stringify(input) },
  );
}

/** Counted deletion blast radius (ADR 0009) — mirrors the server shape. */
export interface AssociationDeleteImpact {
  history: { ingest_files: number; delivery_log: number };
  reference_items: number;
}

export async function getAssociationDeleteImpact(
  collectionId: string,
  id: string,
): Promise<AssociationDeleteImpact> {
  const data = await associationFetch<{ impact: AssociationDeleteImpact }>(
    collectionId,
    `/${encodeURIComponent(id)}/impact`,
  );
  return data.impact;
}

export async function deleteAssociation(
  collectionId: string,
  id: string,
): Promise<void> {
  await associationFetch<{ deleted: boolean }>(
    collectionId,
    `/${encodeURIComponent(id)}`,
    { method: "DELETE" },
  );
}

// ---------------------------------------------------------------------------
// Delivery status + actions (Slice D)
// ---------------------------------------------------------------------------

/** Recent delivery_log rows + per-status counts for a deliver association. */
export async function listDeliveries(
  collectionId: string,
  id: string,
): Promise<DeliveryListing> {
  return associationFetch<DeliveryListing>(
    collectionId,
    `/${encodeURIComponent(id)}/deliveries`,
  );
}

/** Dead-letter recovery: put a dead delivery back into the retry path. */
export async function redeliverDelivery(
  collectionId: string,
  id: string,
  deliveryId: string,
): Promise<Delivery> {
  const data = await associationFetch<{ delivery: Delivery }>(
    collectionId,
    `/${encodeURIComponent(id)}/deliveries/${encodeURIComponent(deliveryId)}/redeliver`,
    { method: "POST" },
  );
  return data.delivery;
}

/** #75: one page of an ingest association's failed or dismissed files. */
export async function listIngestFiles(
  collectionId: string,
  id: string,
  status: ListableIngestStatus,
  cursor: string | null,
): Promise<IngestFileListing> {
  const params = new URLSearchParams({ status });
  if (cursor) params.set("cursor", cursor);
  return associationFetch<IngestFileListing>(
    collectionId,
    `/${encodeURIComponent(id)}/ingest-files?${params}`,
  );
}

/** #75: retry or dismiss failed files; returns how many moved. */
export async function moveIngestFiles(
  collectionId: string,
  id: string,
  move: IngestFileMove,
  selection: IngestFileSelection,
): Promise<number> {
  const data = await associationFetch<{ retried?: number; dismissed?: number }>(
    collectionId,
    `/${encodeURIComponent(id)}/ingest-files/${move}`,
    { method: "POST", body: JSON.stringify(selection) },
  );
  return (move === "retry" ? data.retried : data.dismissed) ?? 0;
}

/** Request a backfill of existing items into a deliver association (Slice C). */
export async function requestBackfill(
  collectionId: string,
  id: string,
): Promise<Backfill> {
  const data = await associationFetch<{ backfill: Backfill }>(
    collectionId,
    `/${encodeURIComponent(id)}/backfill`,
    { method: "POST" },
  );
  return data.backfill;
}

/** Poll a backfill request (queued → running → completed|failed). */
export async function getBackfill(
  collectionId: string,
  id: string,
  backfillId: string,
): Promise<Backfill> {
  const data = await associationFetch<{ backfill: Backfill }>(
    collectionId,
    `/${encodeURIComponent(id)}/backfills/${encodeURIComponent(backfillId)}`,
  );
  return data.backfill;
}
