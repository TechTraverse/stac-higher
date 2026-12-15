/**
 * Capability checks + the gated-route policy table (ROADMAP §7).
 *
 * Capabilities derive from the canonical identity (`locals.auth`) produced by
 * the claims-mapping layer — this module never reads tokens or cookies.
 *
 * §7 capability table, as it applies to today's Astro API surface:
 *   - Reads stay open (anonymous built-in catalog/extension reads keep working; `/api/proxy` and
 *     the preview/resolve-schema utilities require a login in-route;
 *     DEFAULT_PUBLIC stays true this phase — visibility is additive later).
 *   - Mutations require operator | admin.
 *   - Audit log viewing: operator (own groups) | admin (all) — enforced in
 *     the /api/audit route, not here, because it is a filtered read.
 */
import type { CanonicalIdentity, CanonicalRole } from "@/lib/auth/types";
import { matchCatalogTransaction } from "@/lib/catalog/transactions";

export const MUTATION_ROLES: readonly CanonicalRole[] = ["operator", "admin"];

export function hasAnyRole(
  identity: CanonicalIdentity,
  roles: readonly CanonicalRole[],
): boolean {
  return identity.roles.some((role) => roles.includes(role));
}

/** §7: create/edit/delete resources requires operator or admin. */
export function canMutate(identity: CanonicalIdentity): boolean {
  return hasAnyRole(identity, MUTATION_ROLES);
}

export function isAdmin(identity: CanonicalIdentity): boolean {
  return identity.roles.includes("admin");
}

/** `test` = test-connection, `backfill` = deliver-association backfill,
 * `redeliver` = dead-letter recovery, `ack`/`resolve` = alert lifecycle
 * transitions (ROADMAP §5 audit action enum; M2-B adds `resolve`). C-3 adds
 * the image verbs (container-images spec §9.1: `image.rescan`,
 * `image.exception`, `image.revoke`; `image.add` is a `create`). #75 adds
 * `retry` and `dismiss`, the verbs on an ingest association's failed files.
 * #252 adds `replay` (and reuses `dismiss`) for the catalog changes the
 * pipeline's dispatcher gave up on. */
export type GatedAction =
  | "create"
  | "update"
  | "delete"
  | "test"
  | "backfill"
  | "redeliver"
  | "ack"
  | "resolve"
  | "deploy"
  | "rerun"
  | "cancel"
  | "rescan"
  | "exception"
  | "revoke"
  | "retry"
  | "dismiss"
  | "replay";

export interface GatedRouteMatch {
  action: GatedAction;
  resourceType: string;
  /** Known for update/delete (from the path); null for create. */
  resourceId: string | null;
}

/** Sub-paths of /api/extensions that are utilities, not extension ids. */
const EXTENSION_UTILITY_PATHS = new Set([
  "import",
  "preview",
  "resolve-schema",
]);

/**
 * POST sub-action routes — the uniform "named action on a parent resource"
 * shape. Each pattern's SINGLE capture group is the audited resource id, so a
 * new sub-action is a one-line entry (no per-route capture-group bookkeeping).
 * Group ownership is enforced in-route for all of them.
 */
const SUB_ACTION_ROUTES: {
  pattern: RegExp;
  action: GatedAction;
  resourceType: string;
}[] = [
  // Slice C: requesting a backfill of existing items into a deliver
  // association (§6.4 — explicit and user-initiated).
  {
    pattern: /^\/api\/collections\/[^/]+\/connections\/([^/]+)\/backfill$/,
    action: "backfill",
    resourceType: "collection_connection",
  },
  // Slice D: redelivering a dead-lettered delivery_log row (§6.4 dead-letter
  // recovery). Audited against the association; the delivery row id stays in
  // the request path recorded in the audit detail.
  {
    pattern:
      /^\/api\/collections\/[^/]+\/connections\/([^/]+)\/deliveries\/[^/]+\/redeliver$/,
    action: "redeliver",
    resourceType: "collection_connection",
  },
  // #75: retrying or dismissing an ingest association's failed files (the
  // `redeliver` analog for ingest). Audited against the association; the
  // selection rides in the request body.
  {
    pattern:
      /^\/api\/collections\/[^/]+\/connections\/([^/]+)\/ingest-files\/retry$/,
    action: "retry",
    resourceType: "collection_connection",
  },
  {
    pattern:
      /^\/api\/collections\/[^/]+\/connections\/([^/]+)\/ingest-files\/dismiss$/,
    action: "dismiss",
    resourceType: "collection_connection",
  },
  // #252: replaying or dismissing the catalog changes the pipeline's
  // dispatcher gave up on (stac_higher.dispatch_dead_letters). Audited
  // against the COLLECTION; the selection rides in the request body.
  {
    pattern: /^\/api\/collections\/([^/]+)\/dispatch-dead-letters\/replay$/,
    action: "replay",
    resourceType: "collection",
  },
  {
    pattern: /^\/api\/collections\/([^/]+)\/dispatch-dead-letters\/dismiss$/,
    action: "dismiss",
    resourceType: "collection",
  },
  {
    pattern: /^\/api\/connections\/([^/]+)\/test$/,
    action: "test",
    resourceType: "connection",
  },
  // M5-A: deploying a revision (the audited verb that changes what a process
  // executes) and requesting a UI test run. Both are audited against the
  // PROCESS id — the revision does not exist yet at deploy time, and the
  // created revision id lands in the audit detail from the 201 body.
  {
    pattern: /^\/api\/processes\/([^/]+)\/revisions$/,
    action: "deploy",
    resourceType: "process_revision",
  },
  {
    pattern: /^\/api\/processes\/([^/]+)\/test$/,
    action: "test",
    resourceType: "process",
  },
  // M5-C: dead-run recovery (the `redeliver` analog). Audited against the
  // PROCESS; the run id stays in the request path recorded in audit detail.
  {
    pattern: /^\/api\/processes\/([^/]+)\/runs\/[^/]+\/rerun$/,
    action: "rerun",
    resourceType: "process",
  },
  // K-4 (spec §5.3, closes I-81): cancel a queued, retrying or running run.
  // Audited against the PROCESS; the run id stays in the audited path.
  {
    pattern: /^\/api\/processes\/([^/]+)\/runs\/[^/]+\/cancel$/,
    action: "cancel",
    resourceType: "process",
  },
  {
    pattern: /^\/api\/processes\/([^/]+)\/sources$/,
    action: "create",
    resourceType: "process_source",
  },
  {
    pattern: /^\/api\/processes\/([^/]+)\/outputs$/,
    action: "create",
    resourceType: "process_output",
  },
  // M2-B: alert lifecycle transitions (§3.3). Group ownership in-route.
  {
    pattern: /^\/api\/alerts\/([^/]+)\/ack$/,
    action: "ack",
    resourceType: "alert",
  },
  {
    pattern: /^\/api\/alerts\/([^/]+)\/resolve$/,
    action: "resolve",
    resourceType: "alert",
  },
  // Modeled as an update of the connection (clears the TOFU pin); the
  // request path in the audit detail distinguishes it from a config edit.
  {
    pattern: /^\/api\/connections\/([^/]+)\/host-key\/reset$/,
    action: "update",
    resourceType: "connection",
  },
  // C-3 (container-images spec §9.1): the image verbs. Rescan is operator+
  // (the guard's gate); exception and revoke are ADMIN, re-checked in-route
  // because the guard gates by operator. Audited against the image id.
  {
    pattern: /^\/api\/images\/([^/]+)\/rescan$/,
    action: "rescan",
    resourceType: "container_image",
  },
  {
    pattern: /^\/api\/images\/([^/]+)\/exception$/,
    action: "exception",
    resourceType: "container_image",
  },
  {
    pattern: /^\/api\/images\/([^/]+)\/revoke$/,
    action: "revoke",
    resourceType: "container_image",
  },
];

/**
 * Match a request against the gated mutation table. Returns null for
 * everything that stays open at the guard (all reads, and the read-shaped POST
 * utilities `preview` / `resolve-schema`, which persist no user data beyond a
 * TTL cache; those two require a login in-route, any role, #212).
 *
 * Today's gated surface is the extensions CRUD and the connections CRUD
 * (Phase 2); Phase 2+ adds associations and collection settings here.
 *
 * Note on connections: this table gates by ROLE (operator|admin). GROUP
 * ownership (§7: operators act only within their own groups) needs the row's
 * group_id, so it is enforced inside the /api/connections routes — the guard
 * cannot see the DB. The route-level denial still lands in the guard's audit
 * row via the response status.
 */
export function matchGatedRoute(
  method: string,
  pathname: string,
): GatedRouteMatch | null {
  const m = method.toUpperCase();
  if (m !== "POST" && m !== "PUT" && m !== "DELETE" && m !== "PATCH") {
    return null;
  }
  const path = pathname.replace(/\/+$/, "") || "/";

  if (m === "POST" && path === "/api/extensions") {
    return { action: "create", resourceType: "extension", resourceId: null };
  }
  if (m === "POST" && path === "/api/extensions/import") {
    return { action: "create", resourceType: "extension", resourceId: null };
  }

  if (m === "POST" && path === "/api/connections") {
    return { action: "create", resourceType: "connection", resourceId: null };
  }

  // C-3: adding an image to the platform-wide registry (container-images
  // spec §9.1, `image.add`). The 202 body carries `id` (the new image), so
  // the guard's created-id extraction audits it.
  if (m === "POST" && path === "/api/images") {
    return { action: "create", resourceType: "container_image", resourceId: null };
  }

  // Phase 9 (M5-A): processes are group-owned; member views, operator+
  // creates/deploys/tests. Group ownership is enforced in-route (the guard
  // cannot see the DB), like connections.
  if (m === "POST" && path === "/api/processes") {
    return { action: "create", resourceType: "process", resourceId: null };
  }
  // X-4: create-or-reuse of a built-in extractor process. Audited as a
  // process create; on reuse the body still carries the (existing) id.
  if (m === "POST" && path === "/api/processes/builtin") {
    return { action: "create", resourceType: "process", resourceId: null };
  }
  const processSourceId = path.match(
    /^\/api\/processes\/[^/]+\/sources\/([^/]+)$/,
  );
  if (processSourceId && (m === "PUT" || m === "PATCH" || m === "DELETE")) {
    return {
      action: m === "DELETE" ? "delete" : "update",
      resourceType: "process_source",
      resourceId: processSourceId[1],
    };
  }
  const processOutputId = path.match(
    /^\/api\/processes\/[^/]+\/outputs\/([^/]+)$/,
  );
  if (processOutputId && m === "DELETE") {
    return {
      action: "delete",
      resourceType: "process_output",
      resourceId: processOutputId[1],
    };
  }
  const processId = path.match(/^\/api\/processes\/([^/]+)$/);
  if (processId) {
    if (m === "PUT" || m === "PATCH") {
      return { action: "update", resourceType: "process", resourceId: processId[1] };
    }
    if (m === "DELETE") {
      return { action: "delete", resourceType: "process", resourceId: processId[1] };
    }
  }

  // M2-C: per-group notification channels (spec §4). /api/alerts/read is a
  // POST but NOT gated — it only moves the caller's own read watermark.
  if (m === "POST" && path === "/api/channels") {
    return {
      action: "create",
      resourceType: "notification_channel",
      resourceId: null,
    };
  }
  const channelId = path.match(/^\/api\/channels\/([^/]+)$/);
  if (channelId) {
    if (m === "PUT" || m === "PATCH") {
      return {
        action: "update",
        resourceType: "notification_channel",
        resourceId: channelId[1],
      };
    }
    if (m === "DELETE") {
      return {
        action: "delete",
        resourceType: "notification_channel",
        resourceId: channelId[1],
      };
    }
  }

  // #265: the external catalogs the server proxy may reach. The 201/200 body
  // carries `id`, so the guard's created-id extraction audits a register.
  if (m === "POST" && path === "/api/proxy-catalogs") {
    return { action: "create", resourceType: "proxy_catalog", resourceId: null };
  }
  const proxyCatalogId = path.match(/^\/api\/proxy-catalogs\/([^/]+)$/);
  if (proxyCatalogId && m === "DELETE") {
    return {
      action: "delete",
      resourceType: "proxy_catalog",
      resourceId: proxyCatalogId[1],
    };
  }

  // Phase 3: minting presigned upload URLs is a gated mutation (operator+),
  // audited by the guard. Phase 7 (P7-C): the same route's STAGED mode (body
  // without `item`) is covered by this row too — its 200 body carries a
  // top-level `id` (the upload session), so the guard's created-id extraction
  // audits the minted session. `GET /api/uploads/[uploadId]` (the poll) is a
  // READ: not gated here; the route requires auth + scopes visibility itself
  // (admin | session group | creator), like the connections check poll.
  if (m === "POST" && path === "/api/uploads") {
    return { action: "create", resourceType: "upload", resourceId: null };
  }

  // Phase 4: collection↔connection ingest associations. Create is audited with
  // the new association id (extracted from the 201 body); update/delete carry
  // the association id from the path. Group ownership is enforced in-route.
  const collConnCreate = path.match(/^\/api\/collections\/([^/]+)\/connections$/);
  if (m === "POST" && collConnCreate) {
    return {
      action: "create",
      resourceType: "collection_connection",
      resourceId: null,
    };
  }
  // ADR 0008 BFF: built-in-catalog browser writes route through
  // /api/catalog/* so the guard can gate them (operator+) and give the
  // catalog plane — the primary data plane — audit coverage. The shared
  // classifier is the same one the BFF route forwards with, so the gated set
  // and the forwarded set cannot drift. Create ids are extracted from the
  // upstream 200/201 body (STAC returns the object).
  const catalogPath = path.match(/^\/api\/catalog\/(.*)$/);
  if (catalogPath) {
    const txn = matchCatalogTransaction(m, catalogPath[1]);
    if (txn) return txn;
  }

  if (m === "POST") {
    for (const route of SUB_ACTION_ROUTES) {
      const match = path.match(route.pattern);
      if (match) {
        return {
          action: route.action,
          resourceType: route.resourceType,
          resourceId: match[1],
        };
      }
    }
  }
  // M2-E: collection platform settings (ownership, exposure, retention,
  // archived). Full-document PUT; group ownership enforced in-route.
  const collSettings = path.match(/^\/api\/collections\/([^/]+)\/settings$/);
  if (collSettings && (m === "PUT" || m === "PATCH")) {
    return {
      action: "update",
      resourceType: "collection_settings",
      resourceId: collSettings[1],
    };
  }

  // Z-2 (virtual cube spec §7): the cube sink on the cube collection [id].
  // Group ownership (the cube collection's, §14.1) is enforced in-route.
  const cubeSink = path.match(/^\/api\/collections\/([^/]+)\/cube-sink$/);
  if (cubeSink && (m === "PUT" || m === "PATCH" || m === "DELETE")) {
    return {
      action: m === "DELETE" ? "delete" : "update",
      resourceType: "cube_sink",
      resourceId: cubeSink[1],
    };
  }

  const collConnId = path.match(
    /^\/api\/collections\/([^/]+)\/connections\/([^/]+)$/,
  );
  if (collConnId) {
    if (m === "PUT" || m === "PATCH") {
      return {
        action: "update",
        resourceType: "collection_connection",
        resourceId: collConnId[2],
      };
    }
    if (m === "DELETE") {
      return {
        action: "delete",
        resourceType: "collection_connection",
        resourceId: collConnId[2],
      };
    }
  }
  const connId = path.match(/^\/api\/connections\/([^/]+)$/);
  if (connId) {
    if (m === "PUT" || m === "PATCH") {
      return { action: "update", resourceType: "connection", resourceId: connId[1] };
    }
    if (m === "DELETE") {
      return { action: "delete", resourceType: "connection", resourceId: connId[1] };
    }
  }

  const idMatch = path.match(/^\/api\/extensions\/([^/]+)$/);
  if (idMatch && !EXTENSION_UTILITY_PATHS.has(idMatch[1])) {
    if (m === "PUT" || m === "PATCH") {
      return {
        action: "update",
        resourceType: "extension",
        resourceId: idMatch[1],
      };
    }
    if (m === "DELETE") {
      return {
        action: "delete",
        resourceType: "extension",
        resourceId: idMatch[1],
      };
    }
  }

  return null;
}
