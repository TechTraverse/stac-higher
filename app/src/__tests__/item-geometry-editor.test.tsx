import { describe, it, expect, vi } from "vitest";
import { render } from "@testing-library/react";
import { TooltipProvider } from "@stac-higher/shared";

const { mapProps } = vi.hoisted(() => ({
  mapProps: { current: null as Record<string, unknown> | null },
}));

// The real Map needs WebGL; record the props it is handed.
vi.mock("react-map-gl/maplibre", () => ({
  default: (props: Record<string, unknown>) => {
    mapProps.current = props;
    return <div data-testid="map">{props.children as React.ReactNode}</div>;
  },
  Source: () => null,
  Layer: () => null,
  NavigationControl: () => null,
}));

import { ItemGeometryEditor } from "@/components/items/ItemGeometryEditor";

describe("ItemGeometryEditor", () => {
  it("passes the bundled maplibre worker URL to its own <Map>", () => {
    render(
      <TooltipProvider>
        <ItemGeometryEditor value={null} onChange={vi.fn()} />
      </TooltipProvider>,
    );
    expect(mapProps.current?.workerUrl).toMatch(/maplibre-gl-worker/);
  });
});
