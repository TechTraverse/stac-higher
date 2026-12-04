import { describe, it, expect } from "vitest";
import { datetimeLocalToRfc3339, rfc3339ToDatetimeLocal } from "@/lib/datetime-local";
import { collectionFormSchema } from "@/lib/stac-api/schemas";
import {
  formToStacCollection,
  loadedAsForm,
  stacCollectionToForm,
} from "@/components/collections/CollectionForm";
import { mergeCollectionEdit } from "@/lib/stac-api/collectionEdit";
import type { StacCollection } from "@/lib/stac-api/types";

describe("datetime-local helpers (#80)", () => {
  it("input without seconds becomes RFC 3339 UTC", () => {
    expect(datetimeLocalToRfc3339("2024-01-01T00:00")).toBe("2024-01-01T00:00:00Z");
  });
  it("keeps seconds and fractions", () => {
    expect(datetimeLocalToRfc3339("2024-01-01T10:20:30")).toBe("2024-01-01T10:20:30Z");
    expect(datetimeLocalToRfc3339("2024-01-01T10:20:30.5")).toBe("2024-01-01T10:20:30.5Z");
  });
  it("display drops fractions (Chromium blanks >3 digits) and parses date-only and +hhmm", () => {
    expect(rfc3339ToDatetimeLocal("2024-01-01T10:20:30.123456789Z")).toBe("2024-01-01T10:20:30");
    expect(rfc3339ToDatetimeLocal("2024-01-01T10:20:00.5Z")).toBe("2024-01-01T10:20");
    expect(rfc3339ToDatetimeLocal("2020-01-01")).toBe("2020-01-01T00:00");
    expect(rfc3339ToDatetimeLocal("2024-01-01T02:00:00+0200")).toBe("2024-01-01T00:00");
  });
  it("stored instant shows in the input, seconds only when non-zero", () => {
    expect(rfc3339ToDatetimeLocal("2024-01-01T00:00:00Z")).toBe("2024-01-01T00:00");
    expect(rfc3339ToDatetimeLocal("2024-01-01T10:20:30Z")).toBe("2024-01-01T10:20:30");
  });
  it("normalises offsets to UTC", () => {
    expect(rfc3339ToDatetimeLocal("2024-01-01T02:00:00+02:00")).toBe("2024-01-01T00:00");
  });
  it("round trips both ways", () => {
    for (const s of ["2024-01-01T00:00:00Z", "2024-06-30T23:59:59Z"]) {
      expect(datetimeLocalToRfc3339(rfc3339ToDatetimeLocal(s))).toBe(s);
    }
    for (const s of ["2024-01-01T00:00", "2024-01-01T10:20:30"]) {
      expect(rfc3339ToDatetimeLocal(datetimeLocalToRfc3339(s))).toBe(s);
    }
  });
  it("null, empty and invalid", () => {
    expect(datetimeLocalToRfc3339("")).toBeNull();
    expect(datetimeLocalToRfc3339(null)).toBeNull();
    expect(datetimeLocalToRfc3339(undefined)).toBeNull();
    expect(datetimeLocalToRfc3339("nonsense")).toBeNull();
    expect(datetimeLocalToRfc3339("2024-13-45T00:00")).toBeNull();
    expect(rfc3339ToDatetimeLocal(null)).toBe("");
    expect(rfc3339ToDatetimeLocal("")).toBe("");
    expect(rfc3339ToDatetimeLocal("nonsense")).toBe("");
  });
});

const base = {
  type: "Collection",
  stac_version: "1.1.0",
  id: "c1",
  description: "d",
  license: "proprietary",
  extent: {
    spatial: { bbox: [[0, 0, 1, 1]] },
    temporal: { interval: [["2024-01-01T00:00:00Z", "2024-02-01T10:20:30Z"]] },
  },
  links: [],
} as unknown as StacCollection;

describe("collection form temporal conversion (#80)", () => {
  it("form to collection emits RFC 3339 with Z", () => {
    const form = { ...stacCollectionToForm(base), temporal_start: "2024-01-01T00:00", temporal_end: "" };
    const out = formToStacCollection(collectionFormSchema.parse(form));
    expect(out.extent.temporal.interval).toEqual([["2024-01-01T00:00:00Z", null]]);
  });
  it("collection to form shows stored dates", () => {
    const f = stacCollectionToForm(base);
    expect(f.temporal_start).toBe("2024-01-01T00:00");
    expect(f.temporal_end).toBe("2024-02-01T10:20:30");
  });
  it("open-ended extents load empty and save null", () => {
    const open = { ...base, extent: { ...base.extent, temporal: { interval: [[null, null]] } } } as StacCollection;
    const f = stacCollectionToForm(open);
    expect(f.temporal_start).toBe("");
    expect(f.temporal_end).toBe("");
    expect(formToStacCollection(f).extent.temporal.interval).toEqual([[null, null]]);
  });
  it("load then save with no edit leaves the stored extent unchanged", () => {
    const edited = formToStacCollection(collectionFormSchema.parse(stacCollectionToForm(base)));
    expect(edited.extent.temporal).toEqual(base.extent.temporal);
    const merged = mergeCollectionEdit({ loaded: loadedAsForm(base), edited, latest: base });
    expect(merged.extent.temporal).toEqual(base.extent.temporal);
  });
  it("nanosecond stored value, untouched, is unchanged on save", () => {
    const ns = "2024-01-01T10:20:30.123456789Z";
    const c = { ...base, extent: { ...base.extent, temporal: { interval: [[ns, null]] } } } as StacCollection;
    const edited = formToStacCollection(collectionFormSchema.parse(stacCollectionToForm(c)));
    const merged = mergeCollectionEdit({ loaded: loadedAsForm(c), edited, latest: c });
    expect(merged.extent.temporal.interval).toEqual([[ns, null]]);
  });
  it("editing End only keeps Start's stored string, even when unparseable", () => {
    for (const start of ["2020-01-01", "2020-01-01T00:00:00+02", "garbage", "2024-01-01T10:20:30.123456789Z"]) {
      const c = { ...base, extent: { ...base.extent, temporal: { interval: [[start, "2024-02-01T00:00:00Z"]] } } } as StacCollection;
      const form = { ...stacCollectionToForm(c), temporal_end: "2024-03-01T00:00" };
      const edited = formToStacCollection(collectionFormSchema.parse(form));
      const merged = mergeCollectionEdit({ loaded: loadedAsForm(c), edited, latest: c });
      expect(merged.extent.temporal.interval).toEqual([[start, "2024-03-01T00:00:00Z"]]);
    }
  });
  it("editing Start only keeps End's stored string", () => {
    const c = { ...base, extent: { ...base.extent, temporal: { interval: [["2024-01-01T00:00:00Z", "2024-02-01T00:00:00.5Z"]] } } } as StacCollection;
    const form = { ...stacCollectionToForm(c), temporal_start: "2024-01-02T00:00" };
    const edited = formToStacCollection(collectionFormSchema.parse(form));
    const merged = mergeCollectionEdit({ loaded: loadedAsForm(c), edited, latest: c });
    expect(merged.extent.temporal.interval).toEqual([["2024-01-02T00:00:00Z", "2024-02-01T00:00:00.5Z"]]);
  });
  it("schema rejects a malformed value and end before start", () => {
    const f = stacCollectionToForm(base);
    expect(collectionFormSchema.safeParse({ ...f, temporal_start: "garbage" }).success).toBe(false);
    expect(
      collectionFormSchema.safeParse({ ...f, temporal_start: "2024-03-01T00:00", temporal_end: "2024-01-01T00:00" })
        .success,
    ).toBe(false);
    expect(collectionFormSchema.safeParse({ ...f, temporal_end: "" }).success).toBe(true);
  });
});
