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
(`_sYYYYDDDHHMMSSt`) for the three sibling bands, and by hour for the previous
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
- Fire: see the next section.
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

## Fire, scored against NOAA (GitHub #354)

`validation/score_fire.py` downloads the L1b files and NOAA's `ABI-L2-FDCC`
for a list of scans from NODD, runs `fire.detect()` locally and compares the
masks pixel by pixel. It is an offline tool (about 2.5 GB of downloads a
sample, to a cache directory outside the repo), not part of CI:

```sh
cd services/pipeline
uv run python -m pipeline.demo.noaa_products.validation.score_fire \
    --cache ~/.cache/stac-higher-fire --sample new-holdout
```

**Scans.** Every CONUS scan that starts at minute 01, 21 or 41 of each hour
(72 a day) of six UTC days, in three samples:

- `tune`: 2026-12-14 and 2026-08-10. Thresholds were chosen here.
- `old-holdout`: 2026-12-16 and 2026-08-12. Held out in round one, looked at
  since, so no longer a true hold-out.
- `new-holdout`: 2026-04-15 and 2026-10-14, one spring and one autumn day,
  named before any of them was scored and scored once, with the code
  frozen. These are the numbers to quote.

**Measures**, by the sun angle at the pixel (day under 80 degrees, terminator
80-95, night over 95): *recall* is the share of NOAA's high-quality fire
pixels (mask codes 10, 11, 13, 30, 31, 33) with one of our detections on the
pixel or a neighbour; *unmatched* is the share of our detections with no
NOAA fire pixel of any code on the pixel or a neighbour. "Round 1" is
`fire.py` as of the first #354 commit, "now" is this version; both scored by
the same harness.

| New hold-out (Apr 15, Oct 14) | Recall round 1 | Recall now | Unmatched round 1 | Unmatched now |
|---|---|---|---|---|
| day | 2117 / 2667 (79.4%) | 2117 / 2667 (**79.4%**) | 591 / 4253 (13.9%) | 591 / 4253 (**13.9%**) |
| terminator | 125 / 154 (81.2%) | 125 / 154 (**81.2%**) | 133 / 392 (33.9%) | 167 / 426 (**39.2%**) |
| night | 400 / 428 (93.5%) | 400 / 428 (**93.5%**) | 503 / 1400 (35.9%) | 505 / 1402 (**36.0%**) |
| all | 2642 / 3249 (81.3%) | 2642 / 3249 (**81.3%**) | 1227 / 6045 (20.3%) | 1263 / 6081 (**20.8%**) |

| Old hold-out (Dec 16, Aug 12) | Recall round 1 | Recall now | Unmatched round 1 | Unmatched now |
|---|---|---|---|---|
| day | 972 / 1321 (73.6%) | 972 / 1321 (73.6%) | 506 / 2405 (21.0%) | 506 / 2405 (21.0%) |
| terminator | 100 / 128 (78.1%) | 111 / 128 (86.7%) | 141 / 336 (42.0%) | 140 / 353 (39.7%) |
| night | 207 / 234 (88.5%) | 218 / 234 (93.2%) | 245 / 788 (31.1%) | 251 / 821 (30.6%) |
| all | 1279 / 1683 (76.0%) | 1301 / 1683 (77.3%) | 892 / 3529 (25.3%) | 897 / 3579 (25.1%) |

| Tuning days (Dec 14, Aug 10) | Recall round 1 | Recall now | Unmatched round 1 | Unmatched now |
|---|---|---|---|---|
| day | 1015 / 1275 (79.6%) | 1016 / 1275 (79.7%) | 389 / 2708 (14.4%) | 390 / 2710 (14.4%) |
| terminator | 197 / 216 (91.2%) | 199 / 216 (92.1%) | 183 / 729 (25.1%) | 184 / 733 (25.1%) |
| night | 656 / 686 (95.6%) | 658 / 686 (95.9%) | 551 / 2415 (22.8%) | 554 / 2420 (22.9%) |
| all | 1868 / 2177 (85.8%) | 1873 / 2177 (86.0%) | 1123 / 5852 (19.2%) | 1128 / 5863 (19.2%) |

The code before #354 (as merged in PR #353) found 57% of the old
hold-out's high-quality pixels and 99% of its detections had no NOAA
counterpart; its earlier figure (84% / 44%) came from 17 scans of one
December afternoon.

**Against the #354 targets** (recall at least 80%, at most 25% unmatched,
in each regime), on the new hold-out: recall is met at the terminator and at
night and missed by 0.6 points by day; unmatched is met by day and **not
met at the terminator (39%) or at night (36%)**. Tuning stopped there; the
reasons follow.

**Cold scenes (round 2).** The fixed 265 K cold-cloud test and the fixed
3.9 µm minimum now follow the scene, from the scan itself: the clear-ground
11.2 µm temperature is the 90th percentile of each 100 km tile (the warmest
of the tile and its neighbours, so a tile full of cloud borrows from a clear
one). At night the cold-cloud threshold is 20 K under that, between 230 and
265 K; by day it stays 265 K, because sunlit ice cloud looks hot at 3.9 µm
and dark at 2.2 µm, and only its cold top gives it away. The 3.9 µm minimum
drops over cold ground to the clear-ground temperature + 15 K, never above
its fixed value. On the cold night of 2026-12-16 recall rose from 13 / 29 to
24 / 29, and at the terminator from 37 / 56 to 48 / 56. On the spring and
autumn days the rule changed no recall and added 34 terminator detections,
all of them unmatched. Lowering the 3.9 µm minimum all the way to the
clear-ground temperature found 1 more pixel at night and raised night
unmatched on the old hold-out from 31% to 50%, so the margin is 15 K.

**Why the night and terminator unmatched stay high.** On the new hold-out,
473 of the 505 unmatched night detections glow at 2.2 µm, as 864 of the 897
matched ones do: something at flaming temperature is there, and with these
bands it looks like the fires NOAA confirms. Most sit in a few places NOAA
examined and called fire-free in every scan (western Cuba, 271 detections
over 36 scans, all on NOAA code 100) or did not examine (Tabasco and the
Texas-Louisiana coast, where oil and gas infrastructure is; NOAA codes 153
and 170). Telling them from fires needs a land-cover or infrastructure layer,
which a run cannot be given (GitHub #347), or tuning towards NOAA's own
misses, which would cost recall.

**Known non-fire heat sources: a flag, from a committed table.** A run has
no mask, but a revision is code, so `fire.py` carries a generated table,
`KNOWN_HEAT_SOURCES`, of pixel centres that fired in at least 6 scans on at
least 2 days while NOAA reported no fire of any code within one pixel in any
of them. It is built from the tuning and old hold-out days and never from
the new hold-out (the harness refuses), and rebuilt in place, with its
provenance written above it, by:

```sh
uv run python -m pipeline.demo.noaa_products.validation.score_fire \
    --cache ~/.cache/stac-higher-fire --sample history --build-known-heat
```

A detection there is kept in the GeoParquet with `persistent_hotspot =
true`, gets mask class 4 instead of a fire class, and is left out of the
item's `fire:pixel_count` and `fire:frp_total_mw`; it is not deleted. The
harness reports the effect as a second table, "without detections at known
non-fire heat sources". **Its effect is small, and that is the finding:**
over the four days only 2 pixels qualify (both on Isla de Cedros, Baja
California). They remove 18 day detections on the tuning days and 4 on the
old hold-out, and none on the new hold-out. Of the 2025 unmatched detections
on the four days, 1612 recur at the same pixel within one day; 757 are at
pixels we also detect on another day, and 724 of those are next to a
detection NOAA confirms in some scan, i.e. at real fires. A table from more
history would grow slowly, and loosening the rule would remove real fire.

**Also measured, kept from round one:**

- *Low-contrast fires.* Most daytime misses stand less than 6 K or 3.5
  standard deviations above their background. Lowering the floor to 5 K by
  day on the tuning days bought 2 points of recall for 7 points of
  unmatched detections, so it was left.
- *The previous scan as a filter.* Detections that are weak and absent five
  minutes earlier are unmatched no more often than the rest, so they are
  kept, flagged `persistent = false` at low confidence. What is left
  unmatched persists from scan to scan; only one earlier scan is read.

**Fire radiative power.** On the 2628 new hold-out pixels where both report
a value, ours is 0.73 of NOAA's at the median (quartiles 0.71-0.75), and the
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
    Water, coast, gas flares and industrial heat are therefore not removed,
    except the few pixels of the generated `KNOWN_HEAT_SOURCES` table, which
    are flagged, not removed.
  - Cloud is "colder than 265 K at 11.2 µm (at night: 20 K colder than the
    scan's own clear ground, never under 230 K), or bright at 2.2 µm by
    day", plus two cloud-edge tests. Thin cirrus and night-time low cloud
    are not identified. By day, clear ground colder than 265 K is still
    treated as cloud, so fires on snow-covered ground by day are missed.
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
  - Thresholds were chosen on four days (two December, two August) and
    scored on two new ones (April, October); snow cover and other years are
    untested. The round-2 changes were not run on the stack.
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
