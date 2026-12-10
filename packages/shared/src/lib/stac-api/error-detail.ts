/**
 * Turn the `detail` of a STAC API error response into one short plain-text
 * line. stac-fastapi sends a string, a FastAPI/pydantic validation list
 * (`[{ loc, msg, type }]`), some other JSON, or nothing. The result is always
 * bounded so a huge list cannot flood a toast, and is text only (render it as
 * text, never as HTML).
 */

const MAX_ENTRIES = 3;
const MAX_PIECE = 160;
const MAX_TOTAL = 300;
/** Leading `loc` segments FastAPI adds that are not part of the field name. */
const LOC_ROOTS = new Set(["body", "query", "path", "header", "cookie"]);

function clip(text: string, max: number): string {
  const t = text.replace(/\s+/g, " ").trim();
  return t.length > max ? `${t.slice(0, max - 1)}…` : t;
}

function formatObject(obj: Record<string, unknown>): string {
  for (const key of ["msg", "message", "detail", "description"]) {
    const v = obj[key];
    if (typeof v === "string" && v.trim()) {
      const loc = Array.isArray(obj.loc) ? formatLoc(obj.loc) : "";
      return loc ? `${loc}: ${v}` : v;
    }
  }
  try {
    return JSON.stringify(obj) ?? "";
  } catch {
    return "";
  }
}

function formatLoc(loc: unknown[]): string {
  const parts = loc.map(String);
  if (parts.length > 1 && LOC_ROOTS.has(parts[0])) parts.shift();
  return parts.join(".");
}

function formatEntry(entry: unknown): string {
  if (typeof entry === "string") return entry;
  if (entry && typeof entry === "object") {
    return formatObject(entry as Record<string, unknown>);
  }
  return entry == null ? "" : String(entry);
}

export function formatStacErrorDetail(detail: unknown): string {
  let out: string;
  if (detail == null) return "";
  if (typeof detail === "string") {
    out = clip(detail, MAX_TOTAL);
  } else if (Array.isArray(detail)) {
    const pieces = detail
      .map((e) => clip(formatEntry(e), MAX_PIECE))
      .filter((p) => p.length > 0);
    out = pieces.slice(0, MAX_ENTRIES).join("; ");
    if (pieces.length > MAX_ENTRIES) {
      out += ` (+${pieces.length - MAX_ENTRIES} more)`;
    }
  } else if (typeof detail === "object") {
    out = clip(formatObject(detail as Record<string, unknown>), MAX_TOTAL);
  } else {
    out = String(detail);
  }
  return out.length > MAX_TOTAL + 20 ? `${out.slice(0, MAX_TOTAL)}…` : out;
}
