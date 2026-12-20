# Checking the gridded GLM product against glmtools

Tracking: GitHub #355

`compare_glm.py` is an offline harness, not a test: it downloads real LCFA
files, grids them with `../glm_grid.py`, and scores the result cell by cell
against a reference. Nothing here runs in CI or touches the platform. Keep
every file it makes **outside the repo** (`C` below).

There are two references:

- **glmtools itself** (github.com/deeplycloudy/glmtools, BSD-3), the
  implementation forecasters use. It needs scipy, pyclipper and lmatools, so
  it runs in a throwaway environment.
- **`reference`**, a second implementation of the same method inside the
  harness, sharing no gridding code with `glm_grid.py`: PROJ's geostationary
  projection set on the lightning ellipsoid for the parallax step, glmtools'
  full pixel-corner lookup for the footprints, and exact polygon / cell
  intersection with shapely. It checks the two shortcuts `glm_grid.py` takes
  (rectangular footprints from 1-D tables, numpy-only navigation). It does
  **not** check that we read glmtools' definitions correctly; only glmtools
  can.

## The hours

All GOES-19, 180 files an hour (179 in the last):

- `2026-351-20`: 17 December 20–21 UTC, 59 MB. Mid-afternoon over South
  America in the wet season, so the disk is as busy as it gets: 91 000 flashes
  and 3.0 million events, storms from the Amazon to northern Argentina. The
  main comparison.
- `2026-352-23`: 18 December 23–24 UTC, 84 MB, 96 000 flashes. Evening storms
  over the Argentina–Paraguay border; holds the live 271 / 300 maxima.
- `2026-352-04`: 18 December 04–05 UTC, 50 MB, 36 000 flashes. Night over the
  Americas. Used only to check the noisy-pixel screen.
- `2026-353-13`: 19 December 13–14 UTC, 38 MB, 18 000 flashes. Morning over
  the Americas, the quietest time of day. Used only to check the screen.

`screen` hours are run through `glm_grid.prepare` and summarised by hand;
the harness has no subcommand for that.

## Commands

```sh
cd services/pipeline
V() { uv run python -m pipeline.demo.noaa_products.validation.compare_glm "$@"; }
C=~/glm-validation
H=2026-351-20

V fetch --cache $C --hour $H

# ours, unscreened (glmtools grids every flash), and the fixed-stamp baseline
V ours --cache $C --hour $H --minutes 5 --out $C/ours-5min --no-screen
git show e3369eb:services/pipeline/src/pipeline/demo/noaa_products/glm_grid.py > $C/glm_grid_fixed_stamp.py
V ours --cache $C --hour $H --minutes 5 --out $C/stamp-5min --code $C/glm_grid_fixed_stamp.py

# glmtools, in its own environment
git clone --depth 1 https://github.com/deeplycloudy/glmtools $C/glmtools   # d9c495e, 2024-11-27
git clone --depth 1 https://github.com/deeplycloudy/lmatools $C/lmatools   # 8d55e11, 2025-05-07
uv venv --python 3.11 $C/venv
VIRTUAL_ENV=$C/venv uv pip install numpy scipy xarray netCDF4 pandas pyclipper scikit-learn pyproj matplotlib h5py
VIRTUAL_ENV=$C/venv uv pip install --no-deps -e $C/lmatools -e $C/glmtools
mkdir -p $C/glmtools-5min && cd $C/glmtools-5min    # glmtools writes its log to the cwd
$C/venv/bin/python $C/glmtools/examples/grid/make_GLM_grids.py \
    -o "$C/glmtools-5min/{dataset_name}" --fixed_grid --split_events \
    --goes_position east --goes_sector full --dx=2.0 --dy=2.0 --dt 300 --float_output \
    $C/lcfa/$H/*.nc
cd -
V glmtools --netcdf $C/glmtools-5min --out $C/glmtools-5min-npz

# the independent reference
V reference --cache $C --hour $H --minutes 5 --out $C/ref-5min \
    --corner-lut $C/glmtools/glmtools/io/G16_corner_lut_fixedgrid.pickle

V compare --a $C/stamp-5min --b $C/glmtools-5min-npz     # before
V compare --a $C/ours-5min  --b $C/glmtools-5min-npz     # after
V compare --a $C/ours-5min  --b $C/ref-5min
V reference --cache $C --hour $H --minutes 5 --out $C/ref-joined-5min \
    --corner-lut $C/glmtools/glmtools/io/G16_corner_lut_fixedgrid.pickle --join-boxes
V compare --a $C/ours-5min  --b $C/ref-joined-5min
V bench --cache $C --hour $H --window 2055 --minutes 5   # time and peak memory, COG included
```

Use `--minutes 1` and `--dt 60` for the 1-minute product. If the full disk is
too much for glmtools on your machine, grid a region instead (drop
`--goes_sector`, add `--ctr_lon --ctr_lat --width --height`): `glmtools`
records the region and `compare` scores only inside it.

## What `compare` prints

For the hour pooled, and for the window with the worst flash-extent-density
correlation:

- `cells_a`, `cells_b`, `cells_both`, `csi` — lit cells on each side, and
  cells lit in both over cells lit in either.
- for `fed` and `toe`, over cells lit on either side (unlit = 0): the ratio of
  the totals, Pearson r, mean absolute error (also as a fraction of B's mean),
  and the share of cells within 5 % and 20 % of B.
- for `mfa`, over cells lit on both sides: the share within 1 % and 10 %.

## Results (unscreened, 12 five-minute windows per hour)

`reference` assigns events to pixels the way glmtools does (plain 28 µrad
boxes); with `--join-boxes` it joins touching boxes as `glm_grid.py` does.
That is the one deliberate difference from glmtools (see the main README).

Hour `2026-351-20` (17 December 20 UTC), the first of two busy hours:

| A vs B | lit-cell CSI | FED r | FED total A/B | FED cells within 5 % | TOE r | MFA within 1 % |
|---|---|---|---|---|---|---|
| fixed 4 × 4 stamp (PR #353) vs glmtools-style reference | 0.647 | 0.548 | 0.979 | 17.9 % | 0.351 | 48.3 % |
| real footprint, no parallax vs glmtools-style reference | 0.695 | 0.625 | 1.002 | 15.1 % | 0.421 | 54.5 % |
| this code vs glmtools-style reference | 0.999 | 0.990 | 0.943 | 84.6 % | 0.9999 | 99.8 % |
| this code vs `--join-boxes` reference | 0.999 | 0.9999 | 1.004 | 96.5 % | 0.9999 | 99.8 % |

Hour `2026-352-23` (18 December 23 UTC), the second busy hour, which held the
live 271 / 300 maxima:

| A vs B | lit-cell CSI | FED r | FED total A/B | FED cells within 5 % | peak FED A / B |
|---|---|---|---|---|---|
| fixed stamp vs glmtools-style reference | 0.706 | 0.775 | 0.966 | 18.4 % | 265 / 328.5 |
| this code vs glmtools-style reference | 0.999 | 0.991 | 0.940 | 83.5 % | 243 / 328.5 |
| this code vs `--join-boxes` reference | 0.999 | 1.0000 | 1.005 | 96.4 % | 243 / 243 |

The 60 one-minute windows of the first hour score the same as its 5-minute
windows. Parallax is most of the gain: the median event moved 3.7 grid cells
(7 km), the largest 5.6. Joining boxes takes about 6 % off total FED and
makes the busiest cells a quarter lower, because in about one pixel in ten
the events straddled a box edge and were counted as two pixels.

Against the `--join-boxes` reference, what is left is the footprint
shortcut. Total FED is 0.4–0.5 % high, because the rectangles' area is not
exactly the quadrilaterals', and cells on the boundary between two CCD zones
differ most.

**Against glmtools itself: not measured yet.** glmtools and lmatools were
installed as above, and its sources were read to take the definitions, the
lightning ellipsoid and the corner lookup; the `make_GLM_grids.py` run was not
made. Until it is, the table above is evidence for the arithmetic, not for our
reading of glmtools. Things that could still differ: glmtools grids with
pyclipper on integer-scaled coordinates, interpolates the corner lookup on a
Delaunay triangulation rather than bilinearly, and repairs inconsistent
parent-child ids by pruning flashes.
