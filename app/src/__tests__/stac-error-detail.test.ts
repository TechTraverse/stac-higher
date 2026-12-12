import { describe, it, expect } from "vitest";
import { formatStacErrorDetail, StacApiError } from "@stac-higher/shared";

describe("formatStacErrorDetail", () => {
  it("returns a string detail trimmed", () => {
    expect(formatStacErrorDetail("  Collection already exists ")).toBe(
      "Collection already exists",
    );
  });

  it("formats a validation list as field path and reason", () => {
    const out = formatStacErrorDetail([
      { loc: ["body", "extent", "spatial", "bbox"], msg: "field required", type: "missing" },
      { loc: ["body", "id"], msg: "ensure this value has at least 1 characters", type: "x" },
    ]);
    expect(out).toBe(
      "extent.spatial.bbox: field required; id: ensure this value has at least 1 characters",
    );
  });

  it("handles list entries without loc and bare strings", () => {
    expect(formatStacErrorDetail([{ msg: "bad" }, "oops"])).toBe("bad; oops");
  });

  it("bounds the number of entries", () => {
    const list = Array.from({ length: 20 }, (_, i) => ({ loc: ["body", `f${i}`], msg: "bad" }));
    const out = formatStacErrorDetail(list);
    expect(out).toContain("f0: bad");
    expect(out).toContain("f2: bad");
    expect(out).not.toContain("f3: bad");
    expect(out).toContain("(+17 more)");
  });

  it("bounds the length of a single huge string", () => {
    const out = formatStacErrorDetail("x".repeat(5000));
    expect(out.length).toBeLessThanOrEqual(300);
    expect(out.endsWith("…")).toBe(true);
  });

  it("uses a message-like string of an object, else compact JSON", () => {
    expect(formatStacErrorDetail({ message: "nope" })).toBe("nope");
    expect(formatStacErrorDetail({ code: "E1" })).toBe('{"code":"E1"}');
  });

  it("returns empty for missing detail", () => {
    expect(formatStacErrorDetail(undefined)).toBe("");
    expect(formatStacErrorDetail(null)).toBe("");
    expect(formatStacErrorDetail("   ")).toBe("");
    expect(formatStacErrorDetail([])).toBe("");
  });
});

describe("StacApiError", () => {
  it("keeps the catalog's error code when given one (#312)", () => {
    const err = new StacApiError(
      "STAC API error: 500 Internal Server Error",
      500,
      "bad",
      "DatatypeMismatchError",
    );
    expect(err.code).toBe("DatatypeMismatchError");
    expect(new StacApiError("boom", 0).code).toBeUndefined();
  });

  it("appends the formatted detail to the message and keeps the raw detail", () => {
    const raw = [{ loc: ["body", "id"], msg: "already exists" }];
    const err = new StacApiError("STAC API error: 400 Bad Request", 400, raw);
    expect(err.message).toBe("STAC API error: 400 Bad Request: id: already exists");
    expect(err.detail).toBe(raw);
  });

  it("leaves the message alone without detail", () => {
    expect(new StacApiError("boom", 0).message).toBe("boom");
  });

  it("does not repeat a detail the message already contains", () => {
    const err = new StacApiError("STAC API error: 404 Not Found", 404, "Not Found");
    expect(err.message).toBe("STAC API error: 404 Not Found");
  });
});
