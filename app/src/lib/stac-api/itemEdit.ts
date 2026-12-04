import { mergeAssets, mergeExtensions, sameJson } from "./collectionEdit";
import type { StacItem } from "./types";

/**
 * The item edit form's save, and the conversions it shares with the form
 * (#229). Same approach as `collectionEdit.ts` (#102): the form owns only what
 * it builds; everything else (links, unknown top-level fields, properties the
 * form never showed, a time range) passes through from the stored item.
 */

// Time: stored RFC 3339 UTC <-> `datetime-local` input value

const pad = (n: number, width = 2) => String(n).padStart(width, "0");

/**
 * The `datetime-local` value (local wall-clock time, no zone) for a stored
 * RFC 3339 instant, at whole-second precision: seconds are shown, any
 * fraction is not. The input cannot hold a fraction, so an untouched field is
 * kept byte-for-byte by the edit merge rather than by round-tripping it.
 * `offsetMinutes` has `Date.getTimezoneOffset()` semantics (UTC minus local);
 * it defaults to the browser's offset at that instant and is injectable so the
 * conversion can be tested under any zone.
 */
export function utcToLocalInput(iso: string, offsetMinutes?: number): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  const offset = offsetMinutes ?? date.getTimezoneOffset();
  const local = new Date(date.getTime() - offset * 60_000);
  return (
    `${pad(local.getUTCFullYear(), 4)}-${pad(local.getUTCMonth() + 1)}-${pad(local.getUTCDate())}` +
    `T${pad(local.getUTCHours())}:${pad(local.getUTCMinutes())}:${pad(local.getUTCSeconds())}`
  );
}

/**
 * The RFC 3339 UTC instant for a `datetime-local` value (`YYYY-MM-DDTHH:mm`,
 * optionally `:ss` and a fraction) read as local wall-clock time. `null` when the
 * value is empty or unparseable. The inverse of {@link utcToLocalInput}.
 */
export function localInputToUtc(value: string, offsetMinutes?: number): string | null {
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,9}))?)?$/.exec(value);
  if (!m) return null;
  const [y, mo, d, h, mi, s = "0", frac = "0"] = m.slice(1);
  const ms = Number(frac.padEnd(3, "0").slice(0, 3));
  const asUtc = Date.UTC(+y, +mo - 1, +d, +h, +mi, +s, ms);
  if (Number.isNaN(asUtc)) return null;
  const offset =
    offsetMinutes ?? new Date(+y, +mo - 1, +d, +h, +mi, +s, ms).getTimezoneOffset();
  return new Date(asUtc + offset * 60_000).toISOString();
}

// Extensions: which properties belong to an extension panel

/** The registry fields the prefix lookup needs (`useExtensions()` rows). */
export interface RegistryEntry {
  id: string;
  prefix: string;
}

/** URL path segments whose field prefix differs from the segment. */
const WELL_KNOWN_PREFIXES: Record<string, string> = {
  projection: "proj",
  scientific: "sci",
  datacube: "cube",
  pointcloud: "pc",
  authentication: "auth",
  "tiled-assets": "tiles",
};

/**
 * The field-name prefix an extension defines (`eo` -> `eo:cloud_cover`), or
 * `null` when it cannot be told. In order: the registry's `prefix` for the
 * app's own `/api/extensions/<id>/schema` URLs; a small table of well-known
 * extensions whose prefix differs from their URL segment; then the
 * `<prefix>/<version>/schema.json` URL layout. The schema's own keys load
 * asynchronously inside the panel, so they cannot seed it.
 */
export function extensionPrefix(url: string, registry: RegistryEntry[] = []): string | null {
  const own = /\/api\/extensions\/([^/]+)\/schema\/?$/.exec(url);
  if (own) {
    let id = own[1];
    try {
      id = decodeURIComponent(id);
    } catch {
      /* keep the raw segment */
    }
    return registry.find((e) => e.id === id)?.prefix || null;
  }
  const m = /\/([^/]+)\/v?\d+(?:\.\d+)*(?:-[^/]+)?\/schema(?:\.json)?$/i.exec(url);
  if (!m) return null;
  return WELL_KNOWN_PREFIXES[m[1].toLowerCase()] ?? m[1];
}

/** The item's properties claimed by one extension: its `<prefix>:*` keys. */
export function extensionOwnedProperties(
  url: string,
  properties: Record<string, unknown>,
  registry: RegistryEntry[] = [],
): Record<string, unknown> {
  const prefix = extensionPrefix(url, registry);
  if (!prefix) return {};
  return Object.fromEntries(
    Object.entries(properties).filter(([key]) => key.startsWith(`${prefix}:`)),
  );
}

/** Item-level names a panel must never write into `item.properties`. */
const ITEM_LEVEL_KEYS = new Set([
  "type",
  "properties",
  "stac_extensions",
  "stac_version",
  "id",
  "geometry",
  "bbox",
  "links",
  "assets",
  "collection",
  // The form's own inputs and the preserved time range.
  "datetime",
  "start_datetime",
  "end_datetime",
]);

/**
 * `undefined`/`null`, `{}`, `[]`, or an array/object whose members are all
 * blank (`[{}]`, `[undefined x4]`, `{bbox: [undefined x4]}`): what a schema
 * form fills in unprompted.
 */
export function isBlank(value: unknown): boolean {
  if (value === undefined || value === null) return true;
  if (Array.isArray(value)) return value.every(isBlank);
  if (typeof value === "object") return Object.values(value).every(isBlank);
  return false;
}

/** The value with blank members removed at every depth (`undefined` if all blank). */
export function pruneBlank(value: unknown): unknown {
  if (Array.isArray(value)) {
    const kept = value.map(pruneBlank).filter((v) => v !== undefined);
    return kept.length ? kept : undefined;
  }
  if (value && typeof value === "object") {
    const kept = Object.entries(value)
      .map(([k, v]) => [k, pruneBlank(v)] as const)
      .filter(([, v]) => v !== undefined);
    return kept.length ? Object.fromEntries(kept) : undefined;
  }
  return value === null ? undefined : value;
}

/**
 * The panel's value, normalised for writing: `undefined` array members become
 * `null` (positions are never removed), `undefined` object members are absent
 * unless the stored value had that member blank (then it is kept), and blank
 * members the stored value already had survive. The one thing trimmed is
 * trailing blank padding RJSF added beyond the stored array's length.
 */
export function normalizeAgainst(value: unknown, stored: unknown): unknown {
  if (Array.isArray(value)) {
    const was = Array.isArray(stored) ? stored : undefined;
    const out = value.map((v, i) => normalizeAgainst(v, was?.[i]) ?? null);
    const floor = was?.length ?? 0;
    while (out.length > floor && isBlank(out[out.length - 1])) out.pop();
    return out;
  }
  if (value && typeof value === "object") {
    const was =
      stored && typeof stored === "object" && !Array.isArray(stored)
        ? (stored as Record<string, unknown>)
        : {};
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(value)) {
      if (v === undefined) continue;
      out[k] = normalizeAgainst(v, was[k]);
    }
    // A blank member the stored value had (null, {}) that the form dropped.
    for (const [k, v] of Object.entries(was)) {
      if (!(k in out) && isBlank(v) && (value as Record<string, unknown>)[k] === undefined) {
        out[k] = v;
      }
    }
    return out;
  }
  return value;
}

/** What the form knows about a loaded extension schema (see `panel-schema.ts`). */
export interface PanelSchema {
  keys: string[];
  defaults: Record<string, unknown>;
}

/**
 * What a panel may write into `item.properties`. RJSF hands back the whole
 * form data, which can carry schema-envelope keys (`type`, `properties`,
 * `stac_extensions`, ...) that must never reach the item (pgstac 500s on a
 * nested `properties`).
 *
 * - Item-level names are never written.
 * - Allowed keys: the loaded schema's own property names (what the panel
 *   renders) plus the extension's `<prefix>:*` keys; without a schema, the
 *   prefix rule, or, when even the prefix is unknown, any namespaced key (one
 *   containing ":").
 * - A key the item did not already store (`stored`) is written only when it is
 *   not blank and not just the schema default RJSF injected, so a panel that
 *   was never touched adds nothing. A stored key, or one the user entered,
 *   still saves. This applies to panel output only, never to generic rows.
 */
export function panelProperties(
  url: string,
  panel: Record<string, unknown>,
  {
    registry = [],
    schema,
    stored,
    seeded,
  }: {
    registry?: RegistryEntry[];
    schema?: PanelSchema;
    stored?: Record<string, unknown>;
    /** The keys the panel was seeded with (when known): it only owns those. */
    seeded?: Set<string>;
  } = {},
): Record<string, unknown> {
  const prefix = extensionPrefix(url, registry);
  const schemaKeys = new Set(schema?.keys ?? []);
  const allowed = (key: string) => {
    if (ITEM_LEVEL_KEYS.has(key)) return false;
    if (schemaKeys.has(key)) return true;
    if (prefix) return key.startsWith(`${prefix}:`);
    return !schema && key.includes(":");
  };
  const out: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(panel)) {
    if (!allowed(key)) continue;
    if (stored && key in stored) {
      // A key the item stores but the panel was never seeded with is not the
      // panel's to write: what it shows is a schema default, not the item.
      if (seeded && !seeded.has(key)) continue;
      // Pruning is only the "did the user change it?" test. Untouched: the
      // stored value as is, not RJSF's padded copy. Edited: the panel's value,
      // with positions and the stored value's blank members kept.
      const pruned = pruneBlank(value);
      if (sameJson(pruned, pruneBlank(stored[key]))) out[key] = stored[key];
      else if (pruned !== undefined) out[key] = normalizeAgainst(value, stored[key]);
      continue;
    }
    const pruned = pruneBlank(value);
    if (pruned === undefined) continue;
    if (schema && key in schema.defaults && sameJson(pruned, pruneBlank(schema.defaults[key]))) continue;
    out[key] = normalizeAgainst(value, undefined);
  }
  return out;
}

/**
 * Once an extension's schema is loaded its panel owns every key the schema
 * defines (not just its `<prefix>:*` ones): move those keys' rows out of the
 * generic list into the panel, so each property has exactly one editor and the
 * panel shows the stored value rather than a default. Returns the claimed keys.
 */
export function claimSchemaKeys({
  url,
  schema,
  properties,
  extensionProperties,
}: {
  url: string;
  schema: PanelSchema;
  properties: ListEntry[];
  extensionProperties: Record<string, Record<string, unknown>>;
}): {
  properties: ListEntry[];
  extensionProperties: Record<string, Record<string, unknown>>;
  claimed: string[];
} {
  const eligible = new Set(schema.keys.filter((k) => !ITEM_LEVEL_KEYS.has(k)));
  const panel = { ...(extensionProperties[url] ?? {}) };
  const claimed: string[] = [];
  const rest = properties.filter((row) => {
    if (!eligible.has(row.key)) return true;
    panel[row.key] = decodePropertyValue(row.value);
    claimed.push(row.key);
    return false;
  });
  if (!claimed.length) return { properties, extensionProperties, claimed };
  return { properties: rest, extensionProperties: { ...extensionProperties, [url]: panel }, claimed };
}

/** Whether any of the item's extensions claims this property key. */
export function isExtensionProperty(
  urls: string[],
  key: string,
  registry: RegistryEntry[] = [],
): boolean {
  return urls.some((url) => {
    const prefix = extensionPrefix(url, registry);
    return prefix !== null && key.startsWith(`${prefix}:`);
  });
}

/** A property value as the generic list shows it (strings stay readable). */
export function encodePropertyValue(value: unknown): string {
  if (typeof value === "string") {
    try {
      JSON.parse(value);
    } catch {
      return value;
    }
  }
  // JSON text, or a string that would otherwise be read back as JSON ("123").
  return JSON.stringify(value);
}

function decodePropertyValue(value: string): unknown {
  try {
    return JSON.parse(value);
  } catch {
    return value;
  }
}

interface ListEntry {
  key: string;
  value: string;
}

/**
 * Re-home properties when the item's extension list changes (and when the
 * registry arrives late), without ever deleting one:
 *
 * - a removed extension's panel values move to the generic list (the panel's
 *   schema keys are not known here, so "when in doubt, preserve");
 * - an extension with no panel yet claims the `<prefix>:*` entries from the
 *   generic list, so swapping `eo/v1.0.0` for `eo/v1.1.0` keeps the values and
 *   a registered extension seeds once the registry has loaded.
 *
 * A panel that already exists is never touched, so user edits are not clobbered.
 */
export function reconcileExtensions({
  urls,
  previous,
  properties,
  extensionProperties,
  registry = [],
  schema,
  stored,
}: {
  urls: string[];
  previous: string[];
  properties: ListEntry[];
  extensionProperties: Record<string, Record<string, unknown>>;
  registry?: RegistryEntry[];
  /** The loaded schema info for an extension URL, when it is cached. */
  schema?: (url: string) => PanelSchema | undefined;
  /** The properties the item already stored. */
  stored?: Record<string, unknown>;
}): { properties: ListEntry[]; extensionProperties: Record<string, Record<string, unknown>> } {
  let list = [...properties];
  const ext = { ...extensionProperties };

  for (const url of previous) {
    if (urls.includes(url)) continue;
    const panel = ext[url] ?? {};
    delete ext[url];
    const held = new Set([
      ...list.map((e) => e.key),
      ...Object.values(ext).flatMap((p) => Object.keys(p ?? {})),
    ]);
    // Only what the panel owns and what is real: never schema-envelope keys,
    // blank defaults nobody typed, or undefined values (not a value, and they
    // would fail the list's validation).
    const kept = panelProperties(url, panel, { registry, schema: schema?.(url), stored });
    for (const [key, value] of Object.entries(kept)) {
      if (value === undefined) continue;
      if (!held.has(key)) list.push({ key, value: encodePropertyValue(value) });
    }
  }

  for (const url of urls) {
    if (url in ext) continue;
    const prefix = extensionPrefix(url, registry);
    if (!prefix) continue;
    const claimed: Record<string, unknown> = {};
    list = list.filter((entry) => {
      if (!entry.key.startsWith(`${prefix}:`)) return true;
      claimed[entry.key] = decodePropertyValue(entry.value);
      return false;
    });
    ext[url] = claimed;
  }
  return { properties: list, extensionProperties: ext };
}

// Save

const MERGED_SEPARATELY = ["properties", "assets", "stac_extensions", "links"];

/**
 * The document to `PUT` for an edit: a three-way merge of
 *
 * - `loaded`: the item as the form saw it when it opened (form-shaped, i.e.
 *   `formToStacItem(stacItemToForm(original))`),
 * - `edited`: the item the form builds from what the user submitted,
 * - `latest`: the stored item, re-read right before the save.
 *
 * Top-level keys the form builds take its value only when the user changed
 * them. `properties` merge per key: a changed key takes the form's value, a key
 * the form showed and the user removed is removed, every other key (including
 * ones the form never showed) stays as stored. `assets` merge per asset key.
 * `links` and any top-level field the form does not build pass through.
 */
export function mergeItemEdit({
  loaded,
  edited,
  latest,
}: {
  loaded: StacItem;
  edited: StacItem;
  latest: StacItem;
}): StacItem {
  const out: Record<string, unknown> = { ...latest };
  const mine = edited as unknown as Record<string, unknown>;
  const base = loaded as unknown as Record<string, unknown>;

  for (const key of new Set([...Object.keys(mine), ...Object.keys(base)])) {
    if (MERGED_SEPARATELY.includes(key)) continue;
    if (!sameJson(mine[key], base[key])) setOrDelete(out, key, mine[key]);
  }

  const properties: Record<string, unknown> = { ...latest.properties };
  for (const key of new Set([...Object.keys(loaded.properties), ...Object.keys(edited.properties)])) {
    if (!sameJson(edited.properties[key], loaded.properties[key])) {
      setOrDelete(properties, key, edited.properties[key]);
    }
  }
  out.properties = properties;

  setOrDelete(out, "assets", mergeAssets(loaded.assets, edited.assets, latest.assets) ?? {});
  setOrDelete(
    out,
    "stac_extensions",
    mergeExtensions(loaded.stac_extensions, edited.stac_extensions, latest.stac_extensions),
  );
  return out as unknown as StacItem;
}

function setOrDelete(target: Record<string, unknown>, key: string, value: unknown) {
  if (value === undefined) delete target[key];
  else target[key] = value;
}
