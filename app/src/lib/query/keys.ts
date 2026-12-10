import type { ImageListQuery } from "@/lib/images/api";
import type { StacSearchBody } from "@/lib/stac-api/types";

export const authKeys = {
  all: () => ["auth"] as const,
  me: () => [...authKeys.all(), "me"] as const,
};

export const extensionKeys = {
  all: () => ["extensions"] as const,
  list: () => [...extensionKeys.all(), "list"] as const,
  detail: (id: string) => [...extensionKeys.all(), id] as const,
};

export const connectionKeys = {
  all: () => ["connections"] as const,
  list: () => [...connectionKeys.all(), "list"] as const,
  detail: (id: string) => [...connectionKeys.all(), id] as const,
  deleteImpact: (id: string) =>
    [...connectionKeys.detail(id), "delete-impact"] as const,
};

/** Ingest/delivery associations, scoped per collection (Phase 4). */
export const associationKeys = {
  all: () => ["associations"] as const,
  list: (collectionId: string) =>
    [...associationKeys.all(), collectionId] as const,
  detail: (collectionId: string, id: string) =>
    [...associationKeys.list(collectionId), id] as const,
  deleteImpact: (collectionId: string, id: string) =>
    [...associationKeys.detail(collectionId, id), "delete-impact"] as const,
  deliveries: (collectionId: string, id: string) =>
    [...associationKeys.detail(collectionId, id), "deliveries"] as const,
  /** #75: every page of every status; mutations invalidate this prefix. */
  ingestFiles: (collectionId: string, id: string) =>
    [...associationKeys.detail(collectionId, id), "ingest-files"] as const,
  ingestFilesByStatus: (collectionId: string, id: string, status: string) =>
    [...associationKeys.ingestFiles(collectionId, id), status] as const,
  backfill: (collectionId: string, id: string, backfillId: string) =>
    [...associationKeys.detail(collectionId, id), "backfill", backfillId] as const,
};

/** Collection platform settings (M2-E). */
export const collectionSettingsKeys = {
  all: () => ["collection-settings"] as const,
  detail: (collectionId: string) =>
    [...collectionSettingsKeys.all(), collectionId] as const,
};

/** Tile-server (titiler-pgstac) reads — the item raster preview (G-5). */
export const servingKeys = {
  all: () => ["serving"] as const,
  itemTileJson: (collectionId: string, itemId: string, assetKey: string) =>
    [...servingKeys.all(), "item-tilejson", collectionId, itemId, assetKey] as const,
  tipgCollections: () => [...servingKeys.all(), "tipg-collections"] as const,
  cubePosition: (collectionId: string, variable: string, lon: number, lat: number) =>
    [...servingKeys.all(), "cube-position", collectionId, variable, lon, lat] as const,
};

/** Alerts + monitoring surfaces (M2-B/M2-D). */
export const alertKeys = {
  all: () => ["alerts"] as const,
  list: (state: string) => [...alertKeys.all(), "list", state] as const,
  unread: () => [...alertKeys.all(), "unread"] as const,
};

/** Cross-collection flow telemetry for /monitoring (M2-D). */
export const monitoringKeys = {
  all: () => ["monitoring"] as const,
  flows: () => [...monitoringKeys.all(), "flows"] as const,
};

/** Per-group notification channels (M2-C/M2-D). */
export const channelKeys = {
  all: () => ["channels"] as const,
  list: () => [...channelKeys.all(), "list"] as const,
};

export const extractorKeys = {
  all: () => ["extractors"] as const,
  builtin: () => [...extractorKeys.all(), "builtin"] as const,
};

export const processKeys = {
  all: () => ["processes"] as const,
  list: () => [...processKeys.all(), "list"] as const,
  detail: (id: string) => [...processKeys.all(), id] as const,
  revisions: (id: string) => [...processKeys.detail(id), "revisions"] as const,
  sources: (id: string) => [...processKeys.detail(id), "sources"] as const,
  outputs: (id: string) => [...processKeys.detail(id), "outputs"] as const,
  runs: (id: string) => [...processKeys.detail(id), "runs"] as const,
} as const;

/** The deployment's hardware profiles (K-2). Deployment config, so it sits
 * outside `processKeys` — a process mutation must not refetch it. */
export const hardwareKeys = {
  all: () => ["hardware"] as const,
  profiles: () => [...hardwareKeys.all(), "profiles"] as const,
};

/** The platform-wide image registry (C-3). Catalog-agnostic like every
 * platform factory; mutations invalidate by the `all()` prefix. */
export const imageKeys = {
  all: () => ["images"] as const,
  list: (filters: ImageListQuery) => [...imageKeys.all(), "list", filters] as const,
  detail: (id: string) => [...imageKeys.all(), "detail", id] as const,
  scan: (imageId: string, scanId: string) =>
    [...imageKeys.all(), "scan", imageId, scanId] as const,
  policy: () => [...imageKeys.all(), "policy"] as const,
} as const;

export const graphKeys = {
  all: () => ["graph"] as const,
  graph: () => [...graphKeys.all(), "pipeline"] as const,
  history: (kind: string, id: string, days: number) =>
    [...graphKeys.all(), "history", kind, id, days] as const,
} as const;

export const stacKeys = {
  all: (endpointUrl: string) => ["stac", endpointUrl] as const,

  landing: (endpointUrl: string) =>
    [...stacKeys.all(endpointUrl), "landing"] as const,

  collections: (endpointUrl: string) =>
    [...stacKeys.all(endpointUrl), "collections"] as const,

  collection: (endpointUrl: string, id: string) =>
    [...stacKeys.collections(endpointUrl), id] as const,

  items: (endpointUrl: string, collectionId: string) =>
    [...stacKeys.collection(endpointUrl, collectionId), "items"] as const,

  item: (endpointUrl: string, collectionId: string, itemId: string) =>
    [...stacKeys.items(endpointUrl, collectionId), itemId] as const,

  search: (endpointUrl: string, params: StacSearchBody) =>
    [...stacKeys.all(endpointUrl), "search", params] as const,
};

/** Virtual cube sink (Z-8b): the Settings tab card's server state. */
export const cubeSinkKeys = {
  all: () => ["cube-sink"] as const,
  detail: (collectionId: string) =>
    [...cubeSinkKeys.all(), "detail", collectionId] as const,
  referenceSources: () => [...cubeSinkKeys.all(), "reference-sources"] as const,
};

/** Server-registered external catalogs the proxy may reach (#265). */
export const proxyCatalogKeys = {
  all: () => ["proxy-catalogs"] as const,
  list: () => [...proxyCatalogKeys.all(), "list"] as const,
};
