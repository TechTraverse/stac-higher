import { useRef, useCallback, useState } from "react";
import { useStore } from "@nanostores/react";
import { $theme } from "@shared/stores/uiStore";
import Map, { NavigationControl, ScaleControl } from "react-map-gl/maplibre";
import type { MapRef, MapMouseEvent } from "react-map-gl/maplibre";
import type { LngLatBoundsLike } from "maplibre-gl";
import "maplibre-gl/dist/maplibre-gl.css";
// maplibre 6 cannot find its worker once bundled; passed as <Map workerUrl>.
import { MAPLIBRE_WORKER_URL } from "@shared/lib/map/maplibre-worker";

const BASEMAP_DARK =
  "https://basemaps.cartocdn.com/gl/dark-matter-gl-style/style.json";
const BASEMAP_LIGHT =
  "https://basemaps.cartocdn.com/gl/positron-gl-style/style.json";

/** Pixels kept clear around `initialBounds` when the map fits them. */
const FIT_PADDING = 50;

interface StacMapProps {
  children?: React.ReactNode;
  className?: string;
  initialBounds?: LngLatBoundsLike;
  onMapRef?: (ref: MapRef) => void;
  onClick?: (e: MapMouseEvent) => void;
  /**
   * Layer ids that answer mouse queries. Without this, `e.features` is empty
   * on every event — it is what turns a plain map into one you can hover.
   */
  interactiveLayerIds?: string[];
  onMouseMove?: (e: MapMouseEvent) => void;
  onMouseLeave?: (e: MapMouseEvent) => void;
  /** CSS cursor over the canvas, e.g. "pointer" while a feature is hovered. */
  cursor?: string;
}

export function StacMap({
  children,
  className = "h-[400px] w-full rounded-lg overflow-hidden",
  initialBounds,
  onMapRef,
  onClick,
  interactiveLayerIds,
  onMouseMove,
  onMouseLeave,
  cursor,
}: StacMapProps) {
  const theme = useStore($theme);
  const mapRef = useRef<MapRef>(null);

  // `load` waits for every source's in-view tiles, which a slow raster source
  // can hold off for a long time; until then the map sat at the world default.
  // So the first bounds are applied at construction, and `load` refits to the
  // bounds current by then (a caller whose bounds arrive later, e.g. the item
  // preview's TileJSON hint).
  const [initialViewState] = useState(() =>
    initialBounds
      ? { bounds: initialBounds, fitBoundsOptions: { padding: FIT_PADDING } }
      : { longitude: 0, latitude: 20, zoom: 1.5 },
  );

  const onLoad = useCallback(() => {
    if (mapRef.current && initialBounds) {
      mapRef.current.fitBounds(initialBounds, { padding: FIT_PADDING, duration: 0 });
    }
    if (mapRef.current && onMapRef) {
      onMapRef(mapRef.current);
    }
  }, [initialBounds, onMapRef]);

  return (
    <Map
      ref={mapRef}
      workerUrl={MAPLIBRE_WORKER_URL}
      initialViewState={initialViewState}
      style={{ width: "100%", height: "100%" }}
      mapStyle={theme === "dark" ? BASEMAP_DARK : BASEMAP_LIGHT}
      onLoad={onLoad}
      onClick={onClick}
      interactiveLayerIds={interactiveLayerIds}
      onMouseMove={onMouseMove}
      onMouseLeave={onMouseLeave}
      cursor={cursor}
      attributionControl={false}
    >
      <NavigationControl position="top-right" />
      <ScaleControl position="bottom-left" />
      {children}
    </Map>
  );
}
