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
| `noaa-glm-1min` | the same LCFA collection | copy | one 3-band COG per 1-minute window |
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
the run triggered by the last band completes it. `noaa-glm-1min` and
`noaa-glm-5min` use the same listing to gather a window's three or fifteen
files (fan-in), acting only when the window's last file arrives. All three
lightning processes are one file, `glm_grid.py`, deployed with a different
`MODE`.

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
0.6 GB an hour (L1b copies, LCFA copies and 252 lightning COGs an hour: 180
per file, 60 one-minute, 12 five-minute), and nothing here sets retention.

## What was measured (local stack, 2026-12-18)

- Fire and 5-minute lightning items were published about a minute after the
  last input file landed on NODD (the ingest poll is the floor).
- Fire, scored against NOAA's `ABI-L2-FDCC` over 17 CONUS scans, counting a
  match within one pixel: 297 of NOAA's 352 high-quality fire pixels found
  (84%); 550 of our 980 detections had a NOAA counterpart (56%), worst near
  sunset.
- Lightning, offline, on one busy hour (17 December 2026 20–21 UTC, 180
  files, 91 000 flashes; method and commands in `validation/README.md`),
  cell by cell against an independent exact reimplementation of glmtools'
  method: lit cells agree at CSI 0.999 and flash extent density at r = 0.9999
  with 96 % of cells within 5 % (the fixed 4 × 4 stamp without parallax that
  this replaced: CSI 0.65, r = 0.55, 18 %). Parallax was most of the error:
  the median event moved 3.7 grid cells. **The run of glmtools itself is
  still owed**, so this shows the arithmetic is right, not that our reading
  of glmtools is.
- A full-disk 5-minute window (15 files, 300 000 events) took 3.3 s and
  1.3 GB at peak, almost all of it writing the COG; a 1-minute window 2.7 s.
  Measured on a laptop outside the container, against the revision's 600 s
  and 4096 MB.
- Screening dropped 2 681 of the hour's 91 458 flashes, every one of them
  from a single pixel near the eastern limb that reported 12–23 one-pixel
  flashes in each 20-second file all hour; unscreened, that pixel was the
  brightest cell on the disk. 941 of 1.2 million groups were dropped as out
  of time order, and 796 flashes flagged as too big or too long were kept.

## What is simplified

- **Fire** is a contextual 3.9 µm / 11.2 µm test after the shape of NOAA's
  FDC algorithm, without its inputs: no visible band, no land/water or
  solar-farm mask, no water-vapour correction, no fire radiative power. A
  cold-cloud threshold and a cloud-edge buffer stand in for a cloud mask.
  The thresholds were tuned on one winter afternoon.
- **Lightning** follows glmtools' fixed-grid method and definitions but is
  not glmtools. The grid is the ABI 2 km full-disk fixed grid.
  - *Footprint.* A GLM pixel is gridded as a rectangle in look-angle space,
    sized from two 1-D tables reduced from glmtools' pixel-corner lookup,
    instead of the lookup's quadrilateral. Against the lookup the corners
    are off by 1.3 µrad on average and 8 µrad at worst (a cell is 56 µrad),
    worst where two CCD zones meet; total flash extent density comes out
    0.4 % high. The lookup was made for GOES-16 and is used for every
    satellite, as glmtools does.
  - *Parallax.* Event locations are moved from the lightning ellipsoid
    (GRS80 + 14 km at the equator, + 6 km at the poles; glmtools' revision 1,
    in use since October 2018) to the look angles the instrument measured.
    An LCFA file does not record its ellipsoid, so this is a constant; if
    NOAA changes it, the grid shifts until the constant follows. The
    ellipsoid is one cloud-top height for all lightning: a storm lower or
    higher than it is still misplaced, by up to a cell or two.
  - *Screening.* Dropped: flashes and groups flagged as out of time order,
    flashes with an event outside the field of view, orphaned events, and
    flashes from a pixel that reports 8 or more one-pixel flashes in one
    20-second file. The last is a heuristic tuned on one hour, not an L2
    flag. Kept, and counted in `glm:flashes_degraded`: flashes flagged as
    over the event-count or duration threshold, which are real lightning cut
    into pieces, so a very active core counts some flashes twice.
  - *Not screened, because L2 cannot say.* Sun glint and solar intrusion,
    false events along the CCD's subarray boundaries, radiation hits and
    platform-disturbance streaks carry no flag in LCFA (the ground system's
    filters have already run and their verdicts are not passed on), and the
    file has no CCD row and column to rebuild them from. Glint could be
    estimated from sun geometry and a water mask; neither is in the process.
  - *Windows.* A window is published once, when its last file arrives, with
    the files stored by then: a 5-minute grid needs 13 of 15, a 1-minute grid
    2 of 3 (`glm:files` says how many), and a late file is never added
    (GitHub #347, #348). Flash ids are per file, so a flash spanning two
    files counts twice, as in glmtools.
- **VIIRS fire points** repackage NOAA's validated product; nothing is
  re-derived from SDRs.
- The **incomplete-scan path** of `noaa-goes-fire` is unit-tested but was
  never hit live: all three bands always arrived in the same poll.
- An output item needs a `bbox` whenever it has a `geometry`; without one it
  is rejected and the run dies without saying why (GitHub #351).
