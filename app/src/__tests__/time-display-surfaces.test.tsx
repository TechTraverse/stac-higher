// Read-only times say their zone (#268): UTC label, local reading and the
// stored string in the tooltip, whatever the browser's zone.
import { describe, it, expect, afterEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { ItemCard } from "@shared/components/items/ItemCard";
import { CollectionCard } from "@shared/components/collections/CollectionCard";
import { Timestamp } from "@shared/components/shared/Timestamp";
import { TimeAgo } from "@/components/shared/TimeAgo";
import type { StacItem, StacCollection } from "@/lib/stac-api/types";

const originalTz = process.env.TZ;
afterEach(() => {
  if (originalTz === undefined) delete process.env.TZ;
  else process.env.TZ = originalTz;
});

const item = (properties: Record<string, unknown>) =>
  ({
    type: "Feature",
    stac_version: "1.0.0",
    id: "i",
    geometry: null,
    properties,
    links: [],
    assets: {},
    collection: "c",
  }) as unknown as StacItem;

const collection = (interval: (string | null)[][]) =>
  ({
    type: "Collection",
    id: "c",
    description: "d",
    license: "MIT",
    links: [],
    extent: { spatial: { bbox: [[0, 0, 1, 1]] }, temporal: { interval } },
  }) as unknown as StacCollection;

describe.each(["America/Denver", "Asia/Kolkata"])("cards in %s", (tz) => {
  it("ItemCard shows the instant in UTC with the local reading as tooltip", () => {
    process.env.TZ = tz;
    const { container } = render(<ItemCard collectionId="c" item={item({ datetime: "2024-03-05T12:34:56.5+02:00" })} />);
    expect(container.textContent).toContain("2024-03-05 10:34:56 UTC");
    const t = container.querySelector("time")!;
    expect(t.title.startsWith("2024-03-05T12:34:56.5+02:00\nLocal: ")).toBe(true);
    expect(t.title).toContain(tz === "Asia/Kolkata" ? "GMT+5:30" : "MST");
  });

  it("ItemCard shows a range, open-ended, in UTC", () => {
    process.env.TZ = tz;
    const { container } = render(
      <ItemCard collectionId="c" item={item({ datetime: null, start_datetime: "2024-03-05T12:00:00Z" })} />,
    );
    expect(container.textContent).toContain("2024-03-05 12:00:00 UTC - ongoing");
  });

  it("CollectionCard labels the date range UTC (a date is the UTC day, not the local one)", () => {
    process.env.TZ = tz;
    const { container } = render(
      <CollectionCard collection={collection([["2020-01-01T00:00:00Z", null]])} />,
    );
    expect(container.textContent).toContain("2020-01-01 UTC - ongoing");
  });

  it("CollectionCard open start", () => {
    process.env.TZ = tz;
    const { container } = render(
      <CollectionCard collection={collection([[null, "2021-06-30T23:59:59Z"]])} />,
    );
    expect(container.textContent).toContain("... - 2021-06-30 UTC");
  });
});

describe("Timestamp", () => {
  it("falls back to the stored text for an unparseable value", () => {
    render(<Timestamp value="whenever" />);
    expect(screen.getByText("whenever")).toBeTruthy();
  });
  it("shows the fallback for no value", () => {
    render(<Timestamp value={null} fallback="never" />);
    expect(screen.getByText("never")).toBeTruthy();
  });
  it("TimeAgo keeps the relative text and adds the exact time", () => {
    process.env.TZ = "America/Denver";
    const then = new Date(Date.now() - 5 * 60_000).toISOString();
    const { container } = render(<TimeAgo value={then} />);
    expect(container.textContent).toBe("5m ago");
    expect(container.querySelector("time")!.title).toContain(then);
    expect(container.querySelector("time")!.title).toContain("Local: ");
  });
  it("TimeAgo for nothing is 'never'", () => {
    const { container } = render(<TimeAgo value={null} />);
    expect(container.textContent).toBe("never");
  });
});
