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
const RFC_RE = /^(\d{4}-\d{2}-\d{2})[Tt ](\d{2}:\d{2})(?::(\d{2})(\.\d+)?)?([Zz]|[+-]\d{2}:\d{2})?$/;

/** Stored RFC 3339 string to a datetime-local value; "" for null/empty/invalid. */
export function rfc3339ToDatetimeLocal(value: string | null | undefined): string {
  if (!value) return "";
  const m = RFC_RE.exec(value.trim());
  if (!m) return "";
  const [, date, hm, sec, frac, zone] = m;
  if (zone && zone.toUpperCase() !== "Z") {
    // Offset instant: normalise to UTC.
    const t = Date.parse(value.trim().replace(" ", "T"));
    if (Number.isNaN(t)) return "";
    const iso = new Date(t).toISOString(); // YYYY-MM-DDTHH:mm:ss.sssZ
    return rfc3339ToDatetimeLocal(iso.replace(".000Z", "Z"));
  }
  if (Number.isNaN(Date.parse(`${date}T${hm}:${sec ?? "00"}Z`))) return "";
  const s = sec && (sec !== "00" || frac) ? `:${sec}${frac ?? ""}` : "";
  return `${date}T${hm}${s}`;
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
