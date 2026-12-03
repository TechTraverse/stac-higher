import { mergeAssets, sameJson } from "./collectionEdit";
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
 * RFC 3339 instant. Seconds are kept (and milliseconds when non-zero).
 * `offsetMinutes` has `Date.getTimezoneOffset()` semantics (UTC minus local);
 * it defaults to the browser's offset at that instant and is injectable so the
 * conversion can be tested under any zone.
 */
export function utcToLocalInput(iso: string, offsetMinutes?: number): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  const offset = offsetMinutes ?? date.getTimezoneOffset();
  const local = new Date(date.getTime() - offset * 60_000);
  const ms = local.getUTCMilliseconds();
  return (
    `${pad(local.getUTCFullYear(), 4)}-${pad(local.getUTCMonth() + 1)}-${pad(local.getUTCDate())}` +
    `T${pad(local.getUTCHours())}:${pad(local.getUTCMinutes())}:${pad(local.getUTCSeconds())}` +
    (ms ? `.${pad(ms, 3)}` : "")
  );
}

/**
 * The RFC 3339 UTC instant for a `datetime-local` value (`YYYY-MM-DDTHH:mm`,
 * optionally `:ss` and `.SSS`) read as local wall-clock time. `null` when the
 * value is empty or unparseable. The inverse of {@link utcToLocalInput}.
 */
export function localInputToUtc(value: string, offsetMinutes?: number): string | null {
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,3}))?)?$/.exec(value);
  if (!m) return null;
  const [y, mo, d, h, mi, s = "0", frac = "0"] = m.slice(1);
  const ms = Number(frac.padEnd(3, "0"));
  const asUtc = Date.UTC(+y, +mo - 1, +d, +h, +mi, +s, ms);
  if (Number.isNaN(asUtc)) return null;
  const offset =
    offsetMinutes ?? new Date(+y, +mo - 1, +d, +h, +mi, +s, ms).getTimezoneOffset();
  return new Date(asUtc + offset * 60_000).toISOString();
}

// Extensions: which properties belong to an extension panel

/**
 * The field-name prefix an extension schema URL conventionally defines
 * (`.../eo/v1.0.0/schema.json` -> `eo`, giving `eo:cloud_cover`), or `null`
 * when the URL does not follow the `<prefix>/<version>/schema.json` layout.
 * The schema's own keys load asynchronously inside the panel, so they cannot
 * seed it; this is the signal available when the form opens.
 */
export function extensionPrefix(url: string): string | null {
  const m = /\/([^/]+)\/v?\d+(?:\.\d+)*(?:-[^/]+)?\/schema(?:\.json)?$/i.exec(url);
  return m ? m[1] : null;
}

/** The item's properties claimed by one extension: its `<prefix>:*` keys. */
export function extensionOwnedProperties(
  url: string,
  properties: Record<string, unknown>,
): Record<string, unknown> {
  const prefix = extensionPrefix(url);
  if (!prefix) return {};
  return Object.fromEntries(
    Object.entries(properties).filter(([key]) => key.startsWith(`${prefix}:`)),
  );
}

/** Whether any of the item's extensions claims this property key. */
export function isExtensionProperty(urls: string[], key: string): boolean {
  return urls.some((url) => {
    const prefix = extensionPrefix(url);
    return prefix !== null && key.startsWith(`${prefix}:`);
  });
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
  if (!sameJson(edited.stac_extensions, loaded.stac_extensions)) {
    setOrDelete(out, "stac_extensions", edited.stac_extensions);
  }
  return out as unknown as StacItem;
}

function setOrDelete(target: Record<string, unknown>, key: string, value: unknown) {
  if (value === undefined) delete target[key];
  else target[key] = value;
}
