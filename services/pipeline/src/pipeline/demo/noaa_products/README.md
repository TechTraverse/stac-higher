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
- Lightning, offline, on two busy hours (17 December 2026 20–21 UTC and
  18 December 23–24 UTC, 180 files and about 93 000 flashes each; method and
  commands in `validation/README.md`), cell by cell against an independent
  exact reimplementation of glmtools' method: lit cells agree at CSI 0.999
  and flash extent density at r = 0.9999, with 96 % of cells within 5 % (the
  fixed 4 × 4 stamp without parallax that this replaced: CSI 0.65–0.71,
  r = 0.55–0.77, 18 %). Parallax was most of the error: the median event
  moved 3.7 grid cells. **The run of glmtools itself is still owed**, so this
  shows the arithmetic is right, not that our reading of glmtools is.
- Deliberately unlike glmtools, events are assigned to GLM pixels by joining
  touching 28 µrad boxes (see "What is simplified"). Plain boxing split about
  one pixel in ten and counted its flashes twice. That was behind the two
  live 5-minute maxima of exactly 271 and 300 on 18 December at 23:25 and
  23:30 UTC: a real storm on the Argentina–Paraguay border (−57.0, −26.1 and
  −58.8, −26.0), seen by one pixel whose events straddled a box edge. 209 and
  177 distinct flashes lit those cells; the values were whole numbers because
  the cells lay wholly inside the pixel. A glmtools-style count there is
  328.5; ours is now 209, and total flash extent density is about 6 % below
  glmtools-style boxing on both hours.
- A full-disk 5-minute window (15 files, 490 000 events) took 3.7 s and
  1.35 GB at peak, almost all of it writing the COG; a 1-minute window 2.9 s.
  Measured on a laptop outside the container, against the revision's 600 s
  and 4096 MB.
- The noisy-pixel screen was checked on four hours on three days, busy and
  quiet, night and day (17 December 20 UTC; 18 December 04 and 23 UTC;
  19 December 13 UTC). It dropped flashes from **one pixel only**, the same
  one every hour: GOES-19 at −28.5, 21.35, over the Atlantic west of the
  Sahara, with nothing else within 3 pixels. That was 2 750–2 850 flashes an
  hour in three hours (3–8 % of the disk's flashes) and 1 070 in the quiet
  hour. Unscreened it was the brightest cell on the disk. In the quiet hour
  it fell to 1–3 a file, so the per-file product keeps 138 of its flashes
  that hour. 5-minute windows keep none, and 1-minute windows keep up to 9 in
  15 of 60 windows. Separately, 941 of 1.2 million groups were dropped as out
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
  - *Pixels.* Events are grouped into GLM pixels by boxing their look
    angles at 28 µrad, as glmtools does, and then joining boxes that touch,
    which glmtools does not. On the four hours checked, joined pixels stayed
    at least 148 µrad apart (the smallest real pitch is about 152) and no
    event lay more than 11 µrad from its pixel's centre. If navigation
    jitter ever grew to a third of a pixel, two pixels could join.
  - *Screening.* Dropped: flashes and groups flagged as out of time order,
    flashes with an event outside the field of view, orphaned events, and
    the one-pixel flashes of noisy pixels. A pixel is noisy with 8 or more
    one-pixel flashes in a 20-second file, or 4 or more with no other
    lightning within about 3 pixels. In a 1- or 5-minute window, a pixel
    caught in any file also loses its isolated one-pixel flashes in the
    other files. These are heuristics checked on four hours, not L2 flags.
    In real storms a pixel had at most 6 one-pixel flashes in a file, and
    those sat among other lightning; the most found alone was 3. A small,
    isolated cell making 4 or more one-pixel flashes in 20 seconds would be
    dropped. The per-file product cannot learn from neighbouring files, so
    it keeps a noisy pixel's leftovers when that pixel is quiet. Kept, and
    counted in `glm:flashes_degraded`: flashes flagged as over the
    event-count or duration threshold, which are real lightning cut into
    pieces, so a very active core counts some flashes twice.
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
