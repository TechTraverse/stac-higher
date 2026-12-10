/**
 * The one formatter for read-only times (#268). Convention: UTC is primary
 * and always labelled (`2024-03-05 12:34:56 UTC`), matching the edit forms'
 * UTC inputs; the local reading and the exact stored string go in a tooltip
 * (`exactTimeTitle`). Nothing here reads a zoneless value in the browser's
 * zone: STAC times are UTC, so a value with no zone is taken as UTC.
 */

const RE =
  /^(\d{4}-\d{2}-\d{2})(?:[Tt ](\d{2}:\d{2})(?::(\d{2})(?:\.(\d+))?)?([Zz]|[+-]\d{2}(?::?\d{2})?)?)?$/;

/** An RFC 3339 instant (or date-only / zoneless, taken as UTC) as a Date; null if not one. */
export function parseInstant(value: string | null | undefined): Date | null {
  if (!value) return null;
  const m = RE.exec(value.trim());
  if (!m) return null;
  const [, date, hm = "00:00", sec = "00", frac = "", zone = "Z"] = m;
  let z = zone.toUpperCase();
  if (z.length === 3) z += ":00";
  else if (z.length === 5) z = `${z.slice(0, 3)}:${z.slice(3)}`;
  // V8 rolls Feb 30 and 24:00 over; require the typed components to survive.
  const wall = Date.parse(`${date}T${hm}:${sec}Z`);
  if (Number.isNaN(wall) || new Date(wall).toISOString().slice(0, 19) !== `${date}T${hm}:${sec}`) {
    return null;
  }
  const t = Date.parse(`${date}T${hm}:${sec}${frac ? `.${frac.slice(0, 3).padEnd(3, "0")}` : ""}${z}`);
  if (Number.isNaN(t)) return null;
  return new Date(t);
}

export type TimePrecision = "date" | "minute" | "second";

/** `2024-03-05 12:34:56 UTC`; null for an empty or unparseable value. */
export function formatUtc(
  value: string | null | undefined,
  precision: TimePrecision = "second",
): string | null {
  const d = parseInstant(value);
  if (!d) return null;
  const iso = d.toISOString(); // +/-YYYYYY for far years; STAC years are 4-digit
  const day = iso.slice(0, 10);
  if (precision === "date") return `${day} UTC`;
  if (precision === "minute") return `${day} ${iso.slice(11, 16)} UTC`;
  return `${day} ${iso.slice(11, 19)} UTC`;
}

/**
 * The instant in the browser's local zone, e.g. `5 Mar 2024, 05:34:56 MST`.
 * `timeZone` is injectable for tests. Null for an empty or unparseable value.
 */
export function formatLocalTime(
  value: string | null | undefined,
  timeZone?: string,
): string | null {
  const d = parseInstant(value);
  if (!d) return null;
  const parts = new Intl.DateTimeFormat("en-US", {
    day: "numeric",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
    timeZoneName: "short",
    timeZone,
  }).formatToParts(d);
  const get = (type: string) => parts.find((p) => p.type === type)?.value ?? "";
  return (
    `${get("day")} ${get("month")} ${get("year")}, ` +
    `${get("hour")}:${get("minute")}:${get("second")} ${get("timeZoneName")}`
  );
}

/** Tooltip text: the exact stored string, then the local reading. */
export function exactTimeTitle(value: string | null | undefined): string | undefined {
  const local = formatLocalTime(value);
  if (!local || !value) return undefined;
  return `${value.trim()}\nLocal: ${local}`;
}
