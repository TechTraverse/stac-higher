/**
 * Access rules for the staged-upload routes (Phase 7 spec §4.1–4.2).
 *
 * The middleware guard enforces ROLE on the mint (POST /api/uploads is in the
 * gated table). These helpers cover the GROUP dimension and the poll route's
 * visibility: a session is visible to admins, to members of its group (the
 * collection's owning group captured at mint time), and to its creator (which
 * is what makes sessions on UNOWNED collections — group_id null — pollable
 * by the operator who minted them). A non-visible row is a 404, not a 403 —
 * existence is scoped, matching the connections/associations convention.
 */
import type { CanonicalIdentity } from "@/lib/auth/types";
import { authzError } from "@/lib/authz/guard";
import { isAdmin } from "@/lib/authz/permissions";
import type { CollectionSettings } from "@/lib/collections/settings";
import { jsonResponse } from "@/lib/http/response";
import type { StagedUpload } from "./storage";

const UUID_PATTERN =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Guard the path param before it hits the uuid column (avoids a 500). */
export function isUploadId(value: string | undefined): value is string {
  return typeof value === "string" && UUID_PATTERN.test(value);
}

/** Poll-route visibility: admin, session group member, or creator. */
export function canSeeStagedUpload(
  identity: CanonicalIdentity,
  upload: StagedUpload,
): boolean {
  if (isAdmin(identity)) return true;
  if (upload.groupId !== null && identity.groups.includes(upload.groupId)) {
    return true;
  }
  return upload.createdBy === identity.sub;
}

/**
 * Mint-time preconditions shared by both modes of `POST /api/uploads`, checked
 * BEFORE any presigned URL is issued. Returns the refusal `Response`, or
 * `null` when the caller may proceed:
 *   1. owning-group membership (admins and unowned collections exempt, ADR 0003) → 403
 *   2. `externally_writable` — only when `requireExternallyWritable` (staged
 *      push; a missing settings row = false) → 403
 *   3. not `archived` (ADR 0011: no new bytes) → 409
 */
export function checkUploadPreconditions(
  identity: CanonicalIdentity,
  settings: CollectionSettings,
  collection: string,
  opts: { requireExternallyWritable: boolean },
): Response | null {
  if (
    settings.groupId !== null &&
    !isAdmin(identity) &&
    !identity.groups.includes(settings.groupId)
  ) {
    return authzError(
      403,
      "forbidden",
      "This collection is owned by a group you are not a member of",
    );
  }
  if (opts.requireExternallyWritable && !settings.externallyWritable) {
    return jsonResponse(403, {
      error: `Collection "${collection}" does not accept external pushes (enable externally_writable in its Settings tab first)`,
      code: "not_externally_writable",
    });
  }
  if (settings.archived) {
    return jsonResponse(409, {
      error: `Collection "${collection}" is archived and takes no item writes`,
      code: "collection_archived",
    });
  }
  return null;
}
