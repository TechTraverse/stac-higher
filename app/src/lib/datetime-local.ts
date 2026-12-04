/**
 * Conversion between an RFC 3339 instant (what STAC stores) and the value of
 * an `<input type="datetime-local">` (`YYYY-MM-DDTHH:mm[:ss[.fff]]`, no zone).
 *
 * The input is defined to hold UTC, not the browser's local time: catalog
 * extents are UTC, and a silent local conversion would shift stored dates.
 * Forms using these helpers must label the field "UTC".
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
  const [, date, hm, sec, frac] = m;
  const out = `${date}T${hm}:${sec ?? "00"}${frac ?? ""}Z`;
  return Number.isNaN(Date.parse(out)) ? null : out;
}
