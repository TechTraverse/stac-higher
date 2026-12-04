/**
 * Conversion between an RFC 3339 instant (what STAC stores) and the value of
 * an `<input type="datetime-local">` (`YYYY-MM-DDTHH:mm[:ss[.fff]]`, no zone).
 *
 * The input is defined to hold UTC, not the browser's local time: catalog
 * extents are UTC, and a silent local conversion would shift stored dates.
 * Forms using these helpers must label the field "UTC" and show
 * {@link formatLocalReading} beneath it (the `LocalTimeHint` component), so
 * both the collection and item edit forms present times the same way (#263).
 *
 * Seconds and fractions are kept when present (the input shows them when
 * non-zero), so load then save with no edit returns the same instant.
 */

const INPUT_RE = /^(\d{4}-\d{2}-\d{2})[Tt ](\d{2}:\d{2})(?::(\d{2})(\.\d+)?)?[Zz]?$/;
const RFC_RE =
  /^(\d{4}-\d{2}-\d{2})(?:[Tt ](\d{2}:\d{2})(?::(\d{2})(\.\d+)?)?([Zz]|[+-]\d{2}(?::?\d{2})?)?)?$/;

/**
 * Stored instant to a datetime-local value; "" for null/empty/unparseable.
 * Display only: fractions are dropped (Chromium blanks the input for more than
 * three fraction digits, and cube collections store nanoseconds), so the save
 * path must keep an untouched bound's stored string (see `mergeExtent`).
 * Also accepts date-only (`2020-01-01`) and `+hhmm` offsets.
 */
export function rfc3339ToDatetimeLocal(value: string | null | undefined): string {
  if (!value) return "";
  const m = RFC_RE.exec(value.trim());
  if (!m) return "";
  const [, date, hm = "00:00", sec, , zone] = m;
  let iso = `${date}T${hm}:${sec ?? "00"}Z`;
  if (zone && zone.toUpperCase() !== "Z") {
    const z = zone.length === 5 ? `${zone.slice(0, 3)}:${zone.slice(3)}` : zone;
    iso = `${date}T${hm}:${sec ?? "00"}${z}`;
  }
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return "";
  const [d, rest] = new Date(t).toISOString().split("T"); // YYYY-MM-DD, HH:mm:ss.sssZ
  const [hh, mm, ss] = [rest.slice(0, 2), rest.slice(3, 5), rest.slice(6, 8)];
  return `${d}T${hh}:${mm}${ss === "00" ? "" : `:${ss}`}`;
}

/** datetime-local value (taken as UTC) to RFC 3339 with `Z`; null for empty/invalid. */
export function datetimeLocalToRfc3339(value: string | null | undefined): string | null {
  if (!value) return null;
  const m = INPUT_RE.exec(value.trim());
  if (!m) return null;
  const [, date, hm, sec, rawFrac] = m;
  // `.000` and no fraction are the same value (some browsers serialise `:56.000`).
  const frac = rawFrac && /^\.0+$/.test(rawFrac) ? "" : rawFrac;
  // V8 accepts Feb 30 and 24:00 and rolls them over; require the parsed
  // instant to round-trip to the typed components.
  const [y, mo, d] = date.split("-").map(Number);
  const [h, mi] = hm.split(":").map(Number);
  const s2 = Number(sec ?? 0);
  // Not Date.UTC(y, ...): it maps years 0-99 to 1900-1999, which would
  // reject a stored open-start sentinel such as 0001-01-01.
  const back = new Date(0);
  back.setUTCFullYear(y, mo - 1, d);
  back.setUTCHours(h, mi, s2, 0);
  const t = back.getTime();
  if (
    Number.isNaN(t) ||
    back.getUTCFullYear() !== y ||
    back.getUTCMonth() !== mo - 1 ||
    back.getUTCDate() !== d ||
    h > 23 ||
    mi > 59 ||
    s2 > 59
  ) {
    return null;
  }
  return `${date}T${hm}:${sec ?? "00"}${frac ?? ""}Z`;
}

/**
 * The same instant as a datetime-local value (taken as UTC), read in the
 * browser's local time zone, e.g. `5 Mar 2024, 05:34:56 MST`. `null` when the
 * value is empty or unparseable. Display only. `timeZone` is injectable for
 * tests (default: the browser's).
 */
export function formatLocalReading(
  value: string | null | undefined,
  timeZone?: string,
): string | null {
  const rfc = datetimeLocalToRfc3339(value);
  if (!rfc) return null;
  const date = new Date(rfc);
  // Fractions are dropped so the reading matches what the input shows.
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
  }).formatToParts(date);
  const get = (type: string) => parts.find((p) => p.type === type)?.value ?? "";
  return (
    `${get("day")} ${get("month")} ${get("year")}, ` +
    `${get("hour")}:${get("minute")}:${get("second")} ${get("timeZoneName")}`
  );
}
