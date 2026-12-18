# NOAA product worked examples (`pipeline.demo.noaa_products`)

Tracking: GitHub #352

Four products built the way a NOAA-like provider would build them on this
platform: from the lowest-level files NOAA publishes on NODD, with **only
extractors and processes** — no platform code. They are worked examples, not
finished products; read "What is simplified" before trusting an output.

| Process | Source (NODD) | Storage | Output |
|---|---|---|---|
| `noaa-goes-fire` | `noaa-goes19` `ABI-L1b-RadC`, bands C06, C07, C14, C15 (one file per band) | copy | fire-mask COG + fire-pixel GeoParquet (with fire radiative power) per scan |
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
(`_sYYYYDDDHHMMSSt`) for the three sibling bands, and by hour for the previous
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
- Fire: see the next section.

## Fire, scored against NOAA (GitHub #354)

`validation/score_fire.py` downloads the L1b files and NOAA's `ABI-L2-FDCC`
for a list of scans from NODD, runs `fire.detect()` locally and compares the
masks pixel by pixel. It is an offline tool (about 5 GB of downloads to a
cache directory outside the repo), not part of CI:

```sh
cd services/pipeline
uv run python -m pipeline.demo.noaa_products.validation.score_fire \
    --cache ~/.cache/stac-higher-fire --sample holdout
```

**Scans.** 288 CONUS scans over 96 hours: every scan that starts at minute
01, 21 or 41 of each hour of four UTC days. The rules and thresholds were
chosen on 2026-12-14 and 2026-08-10 (`--sample tune`) and then frozen; the
numbers to quote are from 2026-12-16 and 2026-08-12 (`--sample holdout`),
which the thresholds never saw.

**Measures**, by the sun angle at the pixel (day under 80 degrees, terminator
80-95, night over 95): *recall* is the share of NOAA's high-quality fire
pixels (mask codes 10, 11, 13, 30, 31, 33) with one of our detections on the
pixel or a neighbour; *unmatched* is the share of our detections with no
NOAA fire pixel of any code on the pixel or a neighbour.

| Held-out days | Recall before | Recall now | Unmatched before | Unmatched now |
|---|---|---|---|---|
| day | 679 / 1321 (51%) | 972 / 1321 (**74%**) | 124730 / 125964 (99%) | 506 / 2405 (**21%**) |
| terminator | 90 / 128 (70%) | 100 / 128 (**78%**) | 8805 / 9037 (97%) | 141 / 336 (**42%**) |
| night | 190 / 234 (81%) | 207 / 234 (**88%**) | 13657 / 14251 (96%) | 245 / 788 (**31%**) |
| all | 959 / 1683 (57%) | 1279 / 1683 (**76%**) | 147192 / 149252 (99%) | 892 / 3529 (**25%**) |

| Tuning days | Recall before | Recall now | Unmatched before | Unmatched now |
|---|---|---|---|---|
| day | 788 / 1275 (62%) | 1015 / 1275 (80%) | 140117 / 142018 (99%) | 389 / 2708 (14%) |
| terminator | 189 / 216 (88%) | 197 / 216 (91%) | 6005 / 6641 (90%) | 183 / 729 (25%) |
| night | 641 / 686 (93%) | 656 / 686 (96%) | 7554 / 9767 (77%) | 551 / 2415 (23%) |
| all | 1618 / 2177 (74%) | 1868 / 2177 (86%) | 153676 / 158426 (97%) | 1123 / 5852 (19%) |

"Before" is `fire.py` as first merged (PR #353), scored by the same harness.
Its earlier figure (84% recall, 44% unmatched) came from 17 scans of one
December afternoon; over whole days it flagged warm marine cloud by the
hundred thousand, and in August its background window emptied over hot land.

**The #354 targets (recall of at least 80%, at most 25% unmatched, in each
regime) are met only to within half a point on the tuning days (79.6% day
recall, 25.1% terminator unmatched) and NOT on the held-out days.** Recall
against every NOAA fire code, low-probability ones included, is 13% on the
held-out days (38% on the tuning days). What the held-out days show:

- *Cold scenes.* On 2026-12-16 recall is 213 / 285 by day and 13 / 29 at
  night. The misses are fires on ground colder than 265 K at 11.2 µm, which
  the cold-cloud test discards, and fires below the fixed 3.9 µm minimum
  (285 K night, 295 K day). Fixed temperatures cannot follow the season;
  NOAA uses a land-surface and weather-model background a run cannot be
  given (GitHub #347). This is the weakest part of the method.
- *Low-contrast fires.* 229 of the 277 August daytime misses stand less
  than 6 K or 3.5 standard deviations above their background. Lowering the
  floor to 5 K by day on the tuning days bought 2 points of recall for 7
  points of unmatched detections, so it was left.
- *Unmatched is not the same as false.* 366 of the 892 unmatched held-out
  detections are on pixels NOAA never tested (water, coast, land cover it
  excludes, block-out zones) or called cloud. About 415 are at pixels
  flagged in three or more of the sampled scans, and 208 of the 245 at night glow at
  2.2 µm, which only something at flaming temperature does: gas flares and
  industrial heat, which NOAA removes with a land-cover mask, and one source
  on the Oregon-California border that NOAA masks as cloud (code 200). A run has no mask
  to remove them with (GitHub #347).
- *The previous scan did not pay as a filter.* On the tuning days 54 of 5852
  detections were weak and absent five minutes earlier, and they were
  unmatched no more often than the rest (20%). They are kept, flagged
  `persistent = false` at low confidence. What is left unmatched persists
  from scan to scan, so a second or third earlier scan would not remove it
  either; only one earlier scan is read.

**Fire radiative power.** On the 1304 held-out pixels where both report a
value, ours is 0.72 of NOAA's at the median (quartiles 0.68-0.75), and the
two rise together (log-log correlation 1.00). The steady shortfall is the
atmosphere, which NOAA corrects for and this does not.

**Why band 6.** NOAA's algorithm screens cloud and sun glint with band 2
(0.64 µm, 0.5 km). Copy mode stores every file, so the band was chosen by
weight (mean file size over the four days, 288 CONUS scans a day):

| Reflective band | Resolution | Mean file | Stored per day |
|---|---|---|---|
| C02 (0.64 µm) | 0.5 km | 48.1 MB | 13.9 GB |
| C05 (1.6 µm) | 1 km | 7.6 MB | 2.2 GB |
| C03 (0.86 µm) | 1 km | 7.4 MB | 2.1 GB |
| C01 (0.47 µm) | 1 km | 5.7 MB | 1.7 GB |
| **C06 (2.2 µm)** | 2 km | 1.6 MB | **0.46 GB** |

The three thermal bands are 3.5 GB a day; band 6 adds 13%, band 2 would add
400%. Band 6 is already on the 2 km grid, sees through smoke that is bright
at 0.64 µm, and at night shows a fire's own glow, which no visible band
does. On 17 daytime tuning scans band 6 gave 83% recall with 8% unmatched;
band 2, block-averaged to 2 km and with the one threshold that matters swept
over six values, gave at best 84% with 12.5%. Only C02 and C06 were tried.

## What is simplified

- **Fire** is a contextual 3.9 µm / 11.2 µm test after the shape of NOAA's
  FDC algorithm, without its inputs; `fire.detect()` lists every rule.
  - No land/water, land-cover or solar-farm mask, no weather model and no
    12-hour history (a run has no static or ancillary inputs: GitHub #347).
    Water, coast, gas flares and industrial heat are therefore not removed.
  - Cloud is "colder than 265 K at 11.2 µm, or bright at 2.2 µm by day",
    plus two cloud-edge tests. Thin cirrus and night-time low cloud are not
    identified. Clear ground colder than 265 K is treated as cloud, so
    fires on it are missed.
  - Band 6 (2.2 µm) stands in for NOAA's band 2. A 3.9 µm excess counts as
    reflected sunlight when the pixel is also brighter at 2.2 µm than its
    surroundings in a fixed ratio; a fire burning under thin bright cloud
    fails that test unless it is strong.
  - Day and night thresholds are blended by the cosine of the sun angle
    between 80 and 90 degrees. Sun glint is a 10 degree cone, with no
    knowledge of where water is.
  - Fire radiative power is the 3.9 µm radiance method (Wooster et al.
    2003) with no atmospheric correction: about 0.72 of NOAA's value. Band
    7 saturates near 411 K, so the largest fires are under-reported, and a
    pixel shared with cloud reads low.
  - Thresholds were chosen on two days (one December, one August) and
    scored on two others; spring and autumn, snow and other years are
    untested. The process itself was not re-run on the stack after this
    change.
- **Lightning** stamps each GLM event as a 4 × 4 block of 2 km cells instead
  of intersecting the event's real footprint, and applies no parallax
  correction; it is not glmtools. The grid is the ABI full-disk fixed grid.
- **VIIRS fire points** repackage NOAA's validated product; nothing is
  re-derived from SDRs.
- The **incomplete-scan path** of `noaa-goes-fire` is unit-tested but was
  never hit live: all three bands always arrived in the same poll.
- An output item needs a `bbox` whenever it has a `geometry`; without one it
  is rejected and the run dies without saying why (GitHub #351).
