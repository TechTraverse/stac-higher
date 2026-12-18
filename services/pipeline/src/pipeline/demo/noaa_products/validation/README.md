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

## The hour

`2026-351-20`: 17 December 2026, 20:00–21:00 UTC, GOES-19, 180 files, 59 MB.
Mid-afternoon over South America in the wet season, so the disk is as busy as
it gets: about 91 000 flashes and 3.0 million events, storms from the Amazon
to northern Argentina, and the sunset terminator crossing the eastern limb
(where the noisy pixel described in the main README sits).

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

## Results (2026-12-18, hour above, 12 five-minute windows, unscreened)

Against the independent `reference`:

| | lit-cell CSI | FED r | FED cells within 5 % | TOE r | MFA within 1 % |
|---|---|---|---|---|---|
| fixed 4 × 4 stamp, no parallax (PR #353) | 0.647 | 0.548 | 17.9 % | 0.351 | 48.3 % |
| real footprint, no parallax | 0.695 | 0.625 | 15.1 % | 0.421 | 54.5 % |
| real footprint + parallax (this code) | 0.999 | 0.9999 | 96.4 % | 0.9999 | 99.8 % |

FED mean absolute error fell from 80 % of the mean to 0.5 %. The 60 one-minute
windows score the same (CSI 0.998, FED r 0.9998). Parallax is most of it: the
median event moved 3.7 grid cells (7 km), the largest 5.6.

What is left between this code and `reference` is the footprint shortcut:
total FED is 0.4 % high (the rectangles' area is not exactly the
quadrilaterals'), and cells on the boundary between two CCD zones differ most.

**Against glmtools itself: not measured yet.** glmtools and lmatools were
installed as above, and its sources were read to take the definitions, the
lightning ellipsoid and the corner lookup; the `make_GLM_grids.py` run was not
made. Until it is, the table above is evidence for the arithmetic, not for our
reading of glmtools. Things that could still differ: glmtools grids with
pyclipper on integer-scaled coordinates, interpolates the corner lookup on a
Delaunay triangulation rather than bilinearly, and repairs inconsistent
parent-child ids by pruning flashes.
