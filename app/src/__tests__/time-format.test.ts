// The one read-only time formatter (#268). TZ is varied per test (Node re-reads
// it on assignment); the UTC reading must never depend on it.
import { describe, it, expect, afterEach } from "vitest";
import { formatUtc, formatLocalTime, exactTimeTitle, parseInstant } from "@shared/lib/time-display";

const originalTz = process.env.TZ;
afterEach(() => {
  if (originalTz === undefined) delete process.env.TZ;
  else process.env.TZ = originalTz;
});

describe.each(["America/Denver", "Asia/Kolkata", "UTC"])("formatUtc in %s", (tz) => {
  it("is the same in every process zone", () => {
    process.env.TZ = tz;
    expect(formatUtc("2024-03-05T12:34:56Z")).toBe("2024-03-05 12:34:56 UTC");
    expect(formatUtc("2024-03-05T12:34:56.123456Z")).toBe("2024-03-05 12:34:56 UTC");
    expect(formatUtc("2024-03-05T12:34:56+02:00")).toBe("2024-03-05 10:34:56 UTC");
    expect(formatUtc("2024-03-05T12:34:56-0530")).toBe("2024-03-05 18:04:56 UTC");
    expect(formatUtc("2024-03-05T12:34:56")).toBe("2024-03-05 12:34:56 UTC"); // no zone: UTC
    expect(formatUtc("2020-01-01")).toBe("2020-01-01 00:00:00 UTC");
  });

  it("date precision", () => {
    process.env.TZ = tz;
    expect(formatUtc("2020-01-01", "date")).toBe("2020-01-01 UTC");
    expect(formatUtc("2020-01-01T23:59:59Z", "date")).toBe("2020-01-01 UTC");
    expect(formatUtc("2020-01-01T23:30:00-05:00", "date")).toBe("2020-01-02 UTC");
  });

  it("minute precision", () => {
    process.env.TZ = tz;
    expect(formatUtc("2024-03-05T12:34:56Z", "minute")).toBe("2024-03-05 12:34 UTC");
  });
});

describe("formatUtc edge values", () => {
  it("is null for empty, null and unparseable values", () => {
    expect(formatUtc(null)).toBeNull();
    expect(formatUtc(undefined)).toBeNull();
    expect(formatUtc("")).toBeNull();
    expect(formatUtc("not a date")).toBeNull();
    expect(formatUtc("2024-02-30T00:00:00Z")).toBeNull();
  });
  it("keeps the open-start sentinel year", () => {
    expect(formatUtc("0001-01-01T00:00:00Z", "date")).toBe("0001-01-01 UTC");
  });
});

describe("formatLocalTime", () => {
  it("reads the instant in the zone, with the zone name", () => {
    expect(formatLocalTime("2024-03-05T12:34:56Z", "America/Denver")).toBe("5 Mar 2024, 05:34:56 MST");
    expect(formatLocalTime("2024-03-05T12:34:56Z", "Asia/Kolkata")).toBe("5 Mar 2024, 18:04:56 GMT+5:30");
  });
  it("follows daylight saving", () => {
    expect(formatLocalTime("2024-03-10T08:59:59Z", "America/Denver")).toBe("10 Mar 2024, 01:59:59 MST");
    expect(formatLocalTime("2024-03-10T09:00:00Z", "America/Denver")).toBe("10 Mar 2024, 03:00:00 MDT");
    expect(formatLocalTime("2024-11-03T07:30:00Z", "America/Denver")).toBe("3 Nov 2024, 01:30:00 MDT");
    expect(formatLocalTime("2024-11-03T08:30:00Z", "America/Denver")).toBe("3 Nov 2024, 01:30:00 MST");
  });
  it("uses the process zone by default", () => {
    process.env.TZ = "Asia/Kolkata";
    expect(formatLocalTime("2024-03-05T12:34:56Z")).toBe("5 Mar 2024, 18:04:56 GMT+5:30");
  });
  it("is null for no value", () => {
    expect(formatLocalTime(null)).toBeNull();
    expect(formatLocalTime("junk")).toBeNull();
  });
});

describe("exactTimeTitle", () => {
  it("carries the stored string and the local reading", () => {
    process.env.TZ = "America/Denver";
    expect(exactTimeTitle("2024-03-05T12:34:56.123456+00:00")).toBe(
      "2024-03-05T12:34:56.123456+00:00\nLocal: 5 Mar 2024, 05:34:56 MST",
    );
  });
  it("is undefined when there is nothing to show", () => {
    expect(exactTimeTitle(null)).toBeUndefined();
    expect(exactTimeTitle("junk")).toBeUndefined();
  });
});

describe("parseInstant", () => {
  it("does not read a zoneless value in the process zone", () => {
    process.env.TZ = "Asia/Kolkata";
    expect(parseInstant("2024-03-05T12:00:00")?.toISOString()).toBe("2024-03-05T12:00:00.000Z");
  });
});
