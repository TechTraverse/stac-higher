import { stripProxyDecoration } from "./proxyDecoration";
import type { StacAsset, StacCollection, StacLink, StacProvider } from "./types";

/**
 * An asset carrying this key is written by a pipeline job (the cube sink's
 * collection writer, Z-5), never by the form: an edit always keeps the stored
 * copy, so a form opened before a publish cannot roll the asset back.
 */
export const PIPELINE_ASSET_MARKER = "stac_higher:cube_sink_id";

/**
 * The document to `PUT` for an edit (#102): a three-way merge of
 *
 * - `loaded`: the document as the form saw it when it opened (form-shaped,
 *   i.e. `formToStacCollection(stacCollectionToForm(original))`),
 * - `edited`: the document the form builds from what the user submitted,
 * - `latest`: the stored document, re-read right before the save.
 *
 * Every key the form does not build passes through from `latest` untouched
 * (`cube:dimensions`, `item_assets`, `renders`, ...). A key the form builds
 * takes the form's value only when the user changed it; otherwise `latest`
 * wins, so a stale form never rolls back another writer. `extent` is merged
 * per part (spatial, temporal), `assets` per asset key, and `stac_extensions`
 * keeps any URL another writer added since the form opened.
 */
export function mergeCollectionEdit(args: {
  loaded: StacCollection;
  edited: StacCollection;
  latest: StacCollection;
}): StacCollection {
  // The re-read came through the login proxy, which decorates it (#259).
  const { loaded, edited } = args;
  const latest = stripProxyDecoration(args.latest);
  const out: Record<string, unknown> = { ...latest };
  const mine = edited as unknown as Record<string, unknown>;
  const base = loaded as unknown as Record<string, unknown>;

  for (const key of Object.keys(mine)) {
    if (SPECIAL_KEYS.has(key)) continue;
    if (!sameJson(mine[key], base[key])) setOrDelete(out, key, mine[key]);
  }

  // Per entry (#124): the form's schemas strip fields they don't know, so an
  // edited entry is laid over its stored copy instead of replacing the list.
  const providers = mergeEntries(loaded.providers, edited.providers, latest.providers, PROVIDER_ENTRY);
  // An untouched list stays as stored; an edited one that ends empty is dropped.
  setOrDelete(out, "providers", providers === latest.providers ? providers : nonEmpty(providers));
  setOrDelete(out, "links", mergeEntries(loaded.links, edited.links, latest.links, LINK_ENTRY));

  setOrDelete(out, "summaries", mergeSummaries(loaded.summaries, edited.summaries, latest.summaries));
  out.extent = mergeExtent(loaded.extent, edited.extent, latest.extent);
  setOrDelete(out, "assets", mergeAssets(loaded.assets, edited.assets, latest.assets));
  setOrDelete(
    out,
    "stac_extensions",
    mergeExtensions(loaded.stac_extensions, edited.stac_extensions, latest.stac_extensions),
  );
  return out as unknown as StacCollection;
}

/** Keys merged by their own rule, not by the generic "changed wins" loop. */
const SPECIAL_KEYS = new Set([
  "extent",
  "assets",
  "stac_extensions",
  "summaries",
  "providers",
  "links",
]);

/** How to merge one kind of list entry: its identity and the fields the form owns. */
interface EntryKind<T> {
  key: (entry: T) => string;
  /** The fields the form shows; one the form leaves empty is removed. */
  owned: readonly string[];
}

const PROVIDER_ENTRY: EntryKind<StacProvider> = {
  key: (p) => p.name,
  owned: ["name", "description", "roles", "url"],
};

// The collection form has no links editor today, so links always compare
// unchanged; this keeps a future editor from stripping `method`, `body`,
// `auth:refs`, ... off every link.
const LINK_ENTRY: EntryKind<StacLink> = {
  key: (l) => JSON.stringify([l.href, l.rel]),
  owned: ["href", "rel", "type", "title"],
};

/**
 * A list merged per entry (#124), the way `mergeAssets` merges per key.
 *
 * An untouched list is the stored list. Otherwise the result follows the
 * form's order: each form entry is matched to the entry it was when the form
 * opened (by identity, else by position for an entry whose identity the user
 * changed), and that entry's stored copy (by identity) is the base:
 *
 * - unchanged: the stored copy, or nothing if another writer removed it;
 * - changed: the form's fields laid over the stored copy, so fields the form
 *   doesn't know survive; an owned field left empty is removed;
 * - no match: a new entry, as the form built it.
 *
 * A loaded entry no form entry matched was removed by the user. Stored
 * entries another writer added since the form opened are kept, at the end.
 */
export function mergeEntries<T extends object>(
  loaded: T[] | undefined,
  edited: T[] | undefined,
  latest: T[] | undefined,
  kind: EntryKind<T>,
): T[] | undefined {
  if (sameJson(edited ?? [], loaded ?? [])) return latest;
  const before = loaded ?? [];
  const mine = edited ?? [];

  // Pair each form entry with a loaded entry: identity first, then position.
  const pairOf = new Array<number | undefined>(mine.length);
  const claimed = new Set<number>();
  mine.forEach((entry, i) => {
    const j = before.findIndex((b, k) => !claimed.has(k) && kind.key(b) === kind.key(entry));
    if (j >= 0) {
      pairOf[i] = j;
      claimed.add(j);
    }
  });
  mine.forEach((_entry, i) => {
    if (pairOf[i] === undefined && i < before.length && !claimed.has(i)) {
      pairOf[i] = i;
      claimed.add(i);
    }
  });

  // Each loaded entry's stored copy, by identity (duplicates in order).
  const storedOf = new Map<number, T>();
  const used = new Set<number>();
  const stored = latest ?? [];
  before.forEach((b, j) => {
    const k = stored.findIndex((s, n) => !used.has(n) && kind.key(s) === kind.key(b));
    if (k >= 0) {
      storedOf.set(j, stored[k]);
      used.add(k);
    }
  });

  const out: T[] = [];
  mine.forEach((entry, i) => {
    const j = pairOf[i];
    if (j === undefined) {
      out.push(withoutEmptyOwned(entry, kind.owned));
    } else if (sameJson(entry, before[j])) {
      if (storedOf.has(j)) out.push(storedOf.get(j)!);
    } else {
      out.push(withoutEmptyOwned({ ...(storedOf.get(j) ?? {}), ...entry } as T, kind.owned));
    }
  });
  stored.forEach((s, n) => {
    // Added by another writer since the form opened.
    if (!used.has(n) && !before.some((b) => kind.key(b) === kind.key(s))) out.push(s);
  });
  return out;
}

function nonEmpty<T>(list: T[] | undefined): T[] | undefined {
  return list && list.length > 0 ? list : undefined;
}

function withoutEmptyOwned<T extends object>(entry: T, owned: readonly string[]): T {
  const out = { ...entry } as Record<string, unknown>;
  for (const field of owned) {
    const v = out[field];
    if (v === undefined || v === "" || (Array.isArray(v) && v.length === 0)) delete out[field];
  }
  return out as T;
}

/**
 * Per summary key (#258): the form only builds the summaries an extension
 * panel owns, so a key it never showed (`platform`, another extension's
 * fields) must stay as stored when a panel field is edited. A changed key
 * takes the form's value, a key the user removed is removed.
 */
function mergeSummaries(
  loaded: StacCollection["summaries"],
  edited: StacCollection["summaries"],
  latest: StacCollection["summaries"],
): StacCollection["summaries"] {
  if (sameJson(edited, loaded)) return latest;
  const out: Record<string, unknown> = { ...latest };
  for (const key of new Set([...Object.keys(loaded ?? {}), ...Object.keys(edited ?? {})])) {
    if (!sameJson(edited?.[key], loaded?.[key])) setOrDelete(out, key, edited?.[key]);
  }
  return Object.keys(out).length ? out : undefined;
}

function mergeExtent(
  loaded: StacCollection["extent"] | undefined,
  edited: StacCollection["extent"],
  latest: StacCollection["extent"] | undefined,
): StacCollection["extent"] {
  if (!latest) return edited;
  const out = { ...latest };
  if (!sameJson(edited.spatial, loaded?.spatial)) out.spatial = edited.spatial;
  out.temporal = mergeTemporal(loaded?.temporal, edited.temporal, latest.temporal);
  return out;
}

/**
 * Per bound of the first interval: a bound the user did not change keeps the
 * stored string byte for byte (the form shows it without fractions, or blank
 * when unparseable), a changed one takes the form's value.
 */
function mergeTemporal(
  loaded: StacCollection["extent"]["temporal"] | undefined,
  edited: StacCollection["extent"]["temporal"],
  latest: StacCollection["extent"]["temporal"] | undefined,
): StacCollection["extent"]["temporal"] {
  if (sameJson(edited, loaded)) return latest ?? edited;
  const mine = edited?.interval?.[0];
  const before = loaded?.interval?.[0];
  const stored = latest?.interval?.[0];
  if (!mine || !stored) return edited;
  const interval = [...(latest?.interval ?? [])];
  interval[0] = [0, 1].map((i) =>
    sameJson(mine[i], before?.[i]) ? (stored[i] ?? null) : mine[i],
  ) as [string | null, string | null];
  const rest = sameJson(edited.interval?.slice(1), loaded?.interval?.slice(1))
    ? interval.slice(1)
    : edited.interval.slice(1);
  return { ...(latest ?? {}), ...edited, interval: [interval[0], ...rest] } as typeof edited;
}

export function mergeAssets(
  loaded: Record<string, StacAsset> | undefined,
  edited: Record<string, StacAsset> | undefined,
  latest: Record<string, StacAsset> | undefined,
): Record<string, StacAsset> | undefined {
  const before = loaded ?? {};
  const mine = edited ?? {};
  const stored = latest ?? {};
  const out: Record<string, StacAsset> = {};
  const keys = new Set([...Object.keys(stored), ...Object.keys(before), ...Object.keys(mine)]);
  for (const key of keys) {
    if (isPipelineAsset(stored[key]) || isPipelineAsset(before[key])) {
      // The pipeline's: the stored copy, or gone if the pipeline removed it.
      if (key in stored) out[key] = stored[key];
      continue;
    }
    const changed = !sameJson(mine[key], before[key]);
    if (!changed) {
      if (key in stored) out[key] = stored[key];
    } else if (key in mine) {
      // The form knows href/type/title/description/roles and strips the rest;
      // lay its fields over the stored asset so extension fields survive.
      const fromForm = mine[key] as unknown as Record<string, unknown>;
      const merged: Record<string, unknown> = { ...(stored[key] ?? {}), ...fromForm };
      for (const field of ["type", "title", "description", "roles"]) {
        if (fromForm[field] === undefined) delete merged[field];
      }
      out[key] = merged as unknown as StacAsset;
    }
    // changed and absent from the form: the user deleted it.
  }
  return Object.keys(out).length > 0 ? out : undefined;
}

export function mergeExtensions(
  loaded: string[] | undefined,
  edited: string[] | undefined,
  latest: string[] | undefined,
): string[] | undefined {
  if (sameJson(edited, loaded)) return latest;
  const before = new Set(loaded ?? []);
  const out = [...(edited ?? [])];
  for (const url of latest ?? []) {
    if (!before.has(url) && !out.includes(url)) out.push(url);
  }
  return out.length > 0 ? out : undefined;
}

function isPipelineAsset(asset: unknown): boolean {
  return typeof asset === "object" && asset !== null && PIPELINE_ASSET_MARKER in asset;
}

function setOrDelete(target: Record<string, unknown>, key: string, value: unknown) {
  if (value === undefined) delete target[key];
  else target[key] = value;
}

/** Deep equality on the JSON the value serialises to (key order ignored). */
export function sameJson(a: unknown, b: unknown): boolean {
  return canonical(a) === canonical(b);
}

function canonical(value: unknown): string {
  return JSON.stringify(value, (_key, v) =>
    v && typeof v === "object" && !Array.isArray(v)
      ? Object.fromEntries(Object.entries(v).sort(([x], [y]) => (x < y ? -1 : x > y ? 1 : 0)))
      : v,
  ) ?? "undefined";
}
