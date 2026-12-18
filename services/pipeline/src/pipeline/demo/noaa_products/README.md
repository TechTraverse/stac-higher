# NOAA product worked examples (`pipeline.demo.noaa_products`)

Tracking: GitHub #352

Four products built the way a NOAA-like provider would build them on this
platform: from the lowest-level files NOAA publishes on NODD, with **only
extractors and processes** — no platform code. They are worked examples, not
finished products; read "What is simplified" before trusting an output.

| Process | Source (NODD) | Storage | Output |
|---|---|---|---|
| `noaa-goes-fire` | `noaa-goes19` `ABI-L1b-RadC`, bands C07, C14, C15 (one file per band) | copy | fire-mask COG + fire-pixel GeoParquet per scan |
| `noaa-glm-grid` | `noaa-goes19` `GLM-L2-LCFA` (one file per 20 s) | copy | 3-band COG (flash extent density, total optical energy, minimum flash area) + flash GeoParquet |
| `noaa-glm-5min` | the same LCFA collection | copy | one 3-band COG per 5-minute window |
| `noaa-viirs-fire-points` | `noaa-nesdis-n21-pds` `VIIRS_EFIRE_VIIRSI_EDR` | reference | GeoParquet of NOAA's 375 m fire pixels, per granule with fire |

All run as `inline_python` on the **`stactools`** platform image, which has
netCDF4, pyproj, geopandas and pyarrow. The `default` image cannot read GLM
files or an L1b file's calibration constants.

## What they show that the GOES demo does not

**Inputs beyond the triggering item.** ABI L1b is one file per band, and a
run is handed only the item that triggered it. `noaa-goes-fire` gets the rest
itself: its source collection is ingested in **copy mode**, so the bytes sit
under `assets/{collection}/{item_id}/{filename}`, and the run's credentials
may list and read that prefix. It lists by the scan-start token
(`_sYYYYDDDHHMMSSt`) for the two sibling bands, and by hour for the previous
scan's C07. A run for a scan whose bands have not all landed writes nothing;
the run triggered by the last band completes it. `noaa-glm-5min` uses the
same listing to gather a window's fifteen files (fan-in), acting only when
the window's last file arrives.

This works with merged mechanisms, but it is a side door, not a contract: it
cannot work for reference-mode sources, it depends on the canonical key
layout, and the platform does not know about the extra inputs (the processes
write their own `derived_from` links). GitHub #347 and #348 track the
supported versions.

**GeoParquet next to a COG.** Detections are published as GeoParquet; each
is paired with a raster so something shows on the map (GitHub #350).

**Per-step COGs instead of a cube.** A process cannot write a Zarr/Icechunk
store, so gridded lightning is one COG per time step (GitHub #349).

## Use

Needs the stack up, `goes-seed` run once (it creates the `goes-nodd`
connection and builds the runtime images) and `CREDENTIALS_MASTER_KEY`.

```sh
cd services/pipeline
uv run python -m pipeline.demo.noaa_products.seed seed
uv run python -m pipeline.demo.noaa_products.seed status
uv run python -m pipeline.demo.noaa_products.seed stop     # disable the ingest
```

`NOAA_DEMO_DATABASE_URL` and `NOAA_DEMO_STAC_URL` override the local
defaults. **Stop it when you are done**: left running it stores roughly
0.5 GB an hour (L1b copies, LCFA copies and 180 lightning COGs an hour), and
nothing here sets retention.

## What was measured (local stack, 2026-12-18)

- Fire and 5-minute lightning items were published about a minute after the
  last input file landed on NODD (the ingest poll is the floor).
- Fire, scored against NOAA's `ABI-L2-FDCC` over 17 CONUS scans, counting a
  match within one pixel: 297 of NOAA's 352 high-quality fire pixels found
  (84%); 550 of our 980 detections had a NOAA counterpart (56%), worst near
  sunset.

## What is simplified

- **Fire** is a contextual 3.9 µm / 11.2 µm test after the shape of NOAA's
  FDC algorithm, without its inputs: no visible band, no land/water or
  solar-farm mask, no water-vapour correction, no fire radiative power. A
  cold-cloud threshold and a cloud-edge buffer stand in for a cloud mask.
  The thresholds were tuned on one winter afternoon.
- **Lightning** stamps each GLM event as a 4 × 4 block of 2 km cells instead
  of intersecting the event's real footprint, and applies no parallax
  correction; it is not glmtools. The grid is the ABI full-disk fixed grid.
- **VIIRS fire points** repackage NOAA's validated product; nothing is
  re-derived from SDRs.
- The **incomplete-scan path** of `noaa-goes-fire` is unit-tested but was
  never hit live: all three bands always arrived in the same poll.
- An output item needs a `bbox` whenever it has a `geometry`; without one it
  is rejected and the run dies without saying why (GitHub #351).
