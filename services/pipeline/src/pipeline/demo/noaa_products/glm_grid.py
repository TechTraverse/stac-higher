"""noaa-glm-grid / noaa-glm-1min / noaa-glm-5min — gridded lightning from GOES
GLM L2 LCFA.

Deployed three times from this one file (a revision's code is one string), by
the `MODE` token:

* ``file`` — one 20-second LCFA file in, one item out: a 3-band COG plus a
  GeoParquet table of the file's flashes;
* ``1min`` / ``5min`` — a fan-in: the run triggered by a window's LAST file
  lists the source collection's canonical prefix for the window's other files
  (3 or 15) and grids them together. One COG per window.

The COG is float32 on the ABI 2 km full-disk fixed grid:

* band 1 flash extent density — for each grid cell, the number of flashes seen
  by each GLM pixel that overlaps it, weighted by the fraction of the cell that
  pixel covers;
* band 2 total optical energy (fJ) — each pixel's event energy, shared among
  the cells it overlaps in proportion to area (energy is conserved);
* band 3 minimum flash area (km^2) — the smallest flash that touched the cell.

Those are glmtools' definitions (github.com/deeplycloudy/glmtools, BSD-3), and
the steps follow its fixed-grid path with numpy only, because glmtools and
scipy are not in the `stactools` image:

1. **Parallax.** LCFA longitudes and latitudes are where the line of sight
   meets a "lightning ellipsoid" above the surface (cloud-top height), not the
   earth. `fixed_grid_angles()` turns them back into the look angles the
   instrument measured, which ARE ABI fixed-grid coordinates.
2. **Footprint.** A GLM pixel is close to a rectangle in look-angle space
   whose size depends on which zone of the variable-pitch CCD it is in.
   `footprint()` reads the size from two 1-D tables reduced from glmtools'
   pixel-corner lookup. (Measured against that lookup: corners off by 1.3
   microradians on average, 8 at worst, against a 56 microradian cell.)
3. **Screening.** `prepare()` drops flashes and groups flagged as out of time
   order, flashes with an event outside the instrument's field of view,
   orphaned events, and the one-pixel flashes of noisy pixels (many such
   flashes at one pixel, or a few with no other lightning nearby; in a window,
   a pixel caught in one file is screened in all). L2 carries no flag for sun
   glint or for subarray-boundary false events; those are NOT screened here.
4. **Gridding.** Events are reduced to GLM pixels (`pixel_ids()`: boxes of
   look angle, joined where they touch, which glmtools does not do), and each
   pixel's rectangle is split over the cells it overlaps (`accumulate()`).

Input handling is narrow on purpose (GeoXO carries no lightning mapper):
everything below `read_lcfa()` works on a plain dict of arrays — events
(lon, lat, energy, parent group), groups (id, parent flash, quality flag) and
flashes (id, area, quality flag) — so another sensor needs a new reader, a
lightning-ellipsoid entry and a footprint table, nothing else.

Runs as `inline_python` on the `stactools` platform image. Top-level imports
are stdlib + numpy only.
"""

import datetime as dt
import json
import os
import re
import tempfile

import numpy as np

OUTPUT_COLLECTION = "__OUTPUT_COLLECTION__"
#: "file" = one item per 20-second LCFA file; "1min" / "5min" = one per window.
MODE = "__MODE__"
ALGORITHM = "demo-grid-0.3"
NAME = re.compile(r"OR_GLM-L2-LCFA_(?P<sat>G\d\d)_s(?P<start>\d{14})")

#: The ABI 2 km FULL-DISK fixed grid (GOES-R PUG vol. 3, L1b): GRS80 earth,
#: perspective-point height, and pixel-centre scan angles in radians. (CONUS
#: would miss most lightning outside the northern summer.)
H = 35786023.0
A, B = 6378137.0, 6356752.31414
SCALE = 5.6e-05
GRIDS = {
    # sat: (lon_0, x0 (west centre), y0 (north centre), cols, rows)
    "G19": (-75.0, -0.151844, 0.151844, 5424, 5424),
    "G16": (-75.0, -0.151844, 0.151844, 5424, 5424),
    "G18": (-137.0, -0.151844, 0.151844, 5424, 5424),
}

#: Equatorial and polar radii (m) of the GLM lightning ellipsoid: GRS80 + 14 km
#: at the equator and + 6 km at the poles. In use since the DO.07 ground-system
#: build of October 2018 (before: 6.394140e6 equatorial). Values as in glmtools
#: `io/lightning_ellipse.py` (revision 1); the method is van Bezooijen et al.
#: 2016, "Image navigation and registration for the geostationary lightning
#: mapper (GLM)", Proc. SPIE 10004, doi:10.1117/12.2242141. An LCFA file does
#: not say which ellipsoid it was navigated to, so this is a constant.
LIGHTNING_ELLIPSOID = (6378137.0 + 14.0e3, 6362755.0)

#: GLM pixel size on the fixed grid, in microradians, at look angles given in
#: milliradians: east-west width by x, north-south height by y. Reduced from
#: glmtools' `io/G16_corner_lut_fixedgrid.pickle` (BSD-3) by averaging its
#: corner offsets along the other axis; linear interpolation between nodes, as
#: glmtools interpolates the lookup. The steps are the CCD's pixel-pitch zones.
PIXEL_X_MRAD = (
    -135, -134, -130, -125, -120, -115, -110, -105, -100, -95, -90, -89, -88, -87, -85, -80,
    -78, -77, -76, -75, -70, -65, -64, -63, -62, -61, -60, -55, -50, -45, -40, -35, -30, -25,
    -20, -15, -10, -5, 0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60, 61, 62, 63, 64, 65, 70,
    75, 76, 77, 78, 80, 85, 87, 88, 89, 90, 95, 100, 105, 110, 115, 120, 125, 130, 134, 135,
)  # fmt: skip
PIXEL_WIDTH_URAD = (
    181.5, 181.5, 181.4, 181.3, 181.2, 181.1, 181.0, 180.9, 180.8, 180.7, 180.6, 193.2, 195.6,
    195.6, 195.5, 195.4, 195.3, 201.9, 210.3, 210.3, 210.1, 210.0, 210.0, 224.1, 224.9, 224.9,
    224.9, 224.8, 224.7, 224.6, 224.5, 224.4, 224.4, 224.3, 224.3, 224.3, 224.3, 224.3, 224.4,
    224.4, 224.5, 224.6, 224.7, 224.8, 224.9, 225.1, 225.3, 225.5, 225.7, 225.9, 226.2, 226.2,
    224.9, 212.3, 211.3, 211.3, 211.6, 211.9, 204.4, 196.9, 196.9, 197.0, 197.3, 197.5, 196.8,
    184.8, 182.5, 182.8, 183.1, 183.5, 183.9, 184.3, 184.7, 185.2, 185.6, 185.9, 185.9,
)  # fmt: skip
PIXEL_Y_MRAD = (
    -135, -134, -130, -125, -120, -115, -113, -112, -111, -110, -105, -102, -101, -100, -99,
    -95, -91, -90, -89, -88, -85, -80, -78, -77, -76, -75, -70, -65, -64, -63, -62, -60, -55,
    -50, -45, -40, -35, -30, -25, -20, -15, -10, -5, 0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50,
    55, 60, 62, 63, 64, 65, 70, 75, 76, 77, 78, 80, 85, 88, 89, 90, 91, 95, 99, 100, 101, 102,
    105, 110, 111, 112, 113, 115, 120, 125, 130, 134, 135,
)  # fmt: skip
PIXEL_HEIGHT_URAD = (
    153.2, 153.2, 153.1, 152.9, 152.8, 152.6, 152.5, 156.8, 166.4, 167.6, 167.4, 167.3, 173.7,
    182.4, 182.4, 182.2, 182.0, 183.1, 192.7, 197.1, 196.9, 196.7, 196.7, 200.1, 211.1, 211.7,
    211.5, 211.3, 211.7, 220.9, 226.2, 226.2, 226.0, 225.8, 225.7, 225.5, 225.4, 225.3, 225.2,
    225.2, 225.1, 225.1, 225.0, 225.0, 225.0, 225.1, 225.1, 225.2, 225.3, 225.3, 225.5, 225.6,
    225.7, 225.9, 226.0, 226.2, 226.3, 219.9, 211.7, 211.3, 211.5, 211.7, 210.9, 199.8, 196.7,
    196.8, 197.0, 197.2, 191.9, 183.2, 182.1, 182.3, 182.5, 182.3, 173.2, 167.4, 167.5, 167.7,
    165.9, 156.7, 152.6, 152.7, 152.9, 153.1, 153.3, 153.4, 153.4,
)  # fmt: skip

#: Look angles beyond this (radians) are outside the field of view the pixel
#: table covers; glmtools drops a flash that has any such event, and so do we.
FIELD_OF_VIEW = 0.1349
#: Events are told apart by GLM pixel by boxing their look angles at this step
#: (radians), as glmtools' `get_lutevents` does, and then — unlike glmtools —
#: joining boxes that touch (see `pixel_ids`). A box is well under the
#: smallest pixel (150 microradians) and the events of one pixel scatter over
#: a few microradians, so one pixel's events can straddle a box edge but two
#: pixels' boxes never touch.
PIXEL_ID_STEP = 28e-6
#: Screening. `flash_quality_flag` / `group_quality_flag` values: 0 good;
#: 1 events out of time order (or parent flash abnormal); 3 event count over
#: threshold; 5 duration over threshold. 3 and 5 mark real lightning that the
#: ground system cut into pieces because it was too big or too long: dropping
#: them would blank the most active storm cores, so they are kept and counted.
#: 1 means the event/group/flash tree itself is unreliable: dropped.
DROP_QUALITY = (1,)
#: MIN_GROUPS_PER_FLASH = 2 would also drop single-group flashes (glmtools
#: `--ngroups`); 1 keeps them.
MIN_GROUPS_PER_FLASH = 1
#: Noisy-pixel screen (a heuristic, not an L2 flag). A pixel's "one-pixel
#: flashes" — flashes no other pixel saw — are dropped when, in one 20-second
#: file, there are REPEAT_LIMIT of them, or ISOLATED_LIMIT of them with no
#: other lightning within ISOLATION_RADIUS (radians, about 3 pixels).
#: Measured on four hours (2026-12-17 20 UTC, 12-18 04 and 23 UTC, 12-19
#: 13 UTC): one GOES-19 pixel at lon -28.5, lat 21.35 reported 3-23 such
#: flashes in nearly every file, at every time of day, with nothing else
#: within 3 pixels. Everywhere else a pixel had at most 6 in a file, and
#: those sat inside storms; the most found with nothing nearby was 3.
#: In a window (1 or 5 minutes), a pixel caught in any file is also stripped
#: of its isolated one-pixel flashes in the window's other files, however few:
#: in a quiet hour the pixel above fell to 1-3 a file in half the files.
#: Pixels within SPOT_MATCH (radians, under half the smallest pixel) of each
#: other in two files are the same pixel. A single 20-second file has no
#: other files to learn from, so the per-file product keeps those leftovers.
REPEAT_LIMIT = 8
ISOLATED_LIMIT = 4
ISOLATION_RADIUS = 6.5e-4
SPOT_MATCH = 7e-5
#: An overlap smaller than this fraction of a cell does not light it.
MIN_OVERLAP = 1e-6


def crs(sat):
    return f"+proj=geos +h={H} +lon_0={GRIDS[sat][0]} +sweep=x +a={A} +b={B} +units=m +no_defs"


def transform(sat):
    from rasterio.transform import Affine

    _, x0, y0, _, _ = GRIDS[sat]
    d = SCALE * H
    return Affine(d, 0.0, x0 * H - d / 2, 0.0, -d, y0 * H + d / 2)


# --------------------------------------------------------------------------- #
# Reading. The only GLM-file-specific code.
# --------------------------------------------------------------------------- #

LCFA_VARIABLES = (
    "event_lat",
    "event_lon",
    "event_energy",
    "event_parent_group_id",
    "group_id",
    "group_parent_flash_id",
    "group_quality_flag",
    "flash_id",
    "flash_lat",
    "flash_lon",
    "flash_energy",
    "flash_area",
    "flash_quality_flag",
    "flash_time_offset_of_first_event",
    "flash_time_offset_of_last_event",
)


def read_lcfa(path):
    """One LCFA file as a dict of plain arrays (fill values become NaN).

    Two repairs glmtools also makes: an event energy below the first
    discretised step (reported as zero, or missing) becomes half that step,
    and a flash area that overflowed its packing becomes the largest value
    the packing can hold.
    """
    import netCDF4

    out = {}
    with netCDF4.Dataset(path) as nc:
        for name in LCFA_VARIABLES:
            out[name] = np.ma.filled(nc[name][:], np.nan) if nc[name].size else np.array([])
        out["time_coverage_start"] = nc.time_coverage_start
        energy, area = nc["event_energy"], nc["flash_area"]
        step = float(energy.add_offset) + float(energy.scale_factor)
        largest = float(area.add_offset) + float(area.scale_factor) * 65535.0
    if out["event_energy"].size:
        low = ~(out["event_energy"] >= step)  # also true for NaN
        out["event_energy"] = np.where(low, 0.5 * step, out["event_energy"])
    if out["flash_area"].size:
        out["flash_area"] = np.where(np.isnan(out["flash_area"]), largest, out["flash_area"])
    return out


# --------------------------------------------------------------------------- #
# Geometry.
# --------------------------------------------------------------------------- #


def fixed_grid_angles(lon, lat, lon_0, radii=LIGHTNING_ELLIPSOID):
    """ABI fixed-grid scan angles (x east, y north; radians) of points given as
    longitude / latitude on the ellipsoid `radii` (equatorial, polar; metres).

    This is the parallax step. An LCFA location is the point where the line of
    sight meets the lightning ellipsoid; putting the point back at that height
    and taking the angles it subtends at the satellite recovers the look
    direction, which is what a fixed-grid coordinate is. Gridding the
    longitude / latitude as if it were on the ground would instead place the
    event too close to the sub-satellite point, by up to several 2 km cells.

    With `radii=(A, B)` this is the plain GRS80 geostationary projection
    (`+proj=geos +sweep=x`, x and y divided by H). Same arithmetic as
    glmtools' `ltg_ellps_lon_lat_to_fixed_grid`.
    """
    re, rp = radii
    dlon = np.radians((np.asarray(lon, "float64") - lon_0 + 180.0) % 360.0 - 180.0)
    # latitudes are geodetic on GRS80; work at the geocentric latitude
    geocentric = np.arctan((B / A) ** 2 * np.tan(np.radians(np.asarray(lat, "float64"))))
    cos, sin = np.cos(geocentric), np.sin(geocentric)
    r = rp / np.sqrt(1.0 - (1.0 - (rp / re) ** 2) * cos * cos)
    # satellite -> point, x toward the earth's centre, y east, z north
    vx = (A + H) - r * cos * np.cos(dlon)
    vy = r * cos * np.sin(dlon)
    vz = r * sin
    return np.arcsin(vy / np.sqrt(vx * vx + vy * vy + vz * vz)), np.arctan(vz / vx)


def footprint(x, y):
    """(width, height) in radians of the GLM pixel at fixed-grid angles x, y."""
    w = np.interp(np.asarray(x) * 1e3, PIXEL_X_MRAD, PIXEL_WIDTH_URAD)
    h = np.interp(np.asarray(y) * 1e3, PIXEL_Y_MRAD, PIXEL_HEIGHT_URAD)
    return w * 1e-6, h * 1e-6


# --------------------------------------------------------------------------- #
# Screening and gridding. Sensor-neutral: plain arrays in, plain arrays out.
# --------------------------------------------------------------------------- #


def _lookup(keys, ids):
    """For each key its index in `ids`, and whether it is there at all."""
    keys, ids = np.asarray(keys), np.asarray(ids)
    if ids.size == 0:
        return np.zeros(keys.shape, "int64"), np.zeros(keys.shape, bool)
    order = np.argsort(ids, kind="stable")
    index = order[np.clip(np.searchsorted(ids[order], keys), 0, ids.size - 1)]
    return index, ids[index] == keys


def pixel_ids(x, y):
    """An integer per event that is the same for events seen by the same GLM
    pixel.

    Look angles are boxed at PIXEL_ID_STEP and boxes that touch (including
    diagonally) are joined. Boxing alone, as glmtools does, splits a pixel
    whose events straddle a box edge into two "pixels" a few microradians
    apart; both are then gridded and every flash that pixel saw is counted
    twice in the cells under it. In one storm on 2026-12-18 that turned 209
    flashes into a flash extent density of 300.
    """
    side = int(0.62 / PIXEL_ID_STEP) + 1
    with np.errstate(invalid="ignore"):
        ix = np.floor((np.nan_to_num(x) + 0.31) / PIXEL_ID_STEP).astype("int64")
        iy = np.floor((np.nan_to_num(y) + 0.31) / PIXEL_ID_STEP).astype("int64")
    boxes, of_event = np.unique(iy * side + ix, return_inverse=True)
    label = np.arange(boxes.size)
    neighbours = [dy * side + dx for dy in (-1, 0, 1) for dx in (-1, 0, 1) if dy or dx]
    while True:  # give each box the smallest label among the boxes it touches
        before = label.copy()
        for step in neighbours:
            at = np.clip(np.searchsorted(boxes, boxes + step), 0, boxes.size - 1)
            touching = boxes[at] == boxes + step
            label[touching] = np.minimum(label[touching], label[at[touching]])
        label = label[label]
        if (label == before).all():
            return boxes[label][of_event.reshape(-1)]


def repeating_pixel_flashes(flash, pixel, n_flashes, x, y, known=None):
    """The one-pixel flashes of noisy pixels, and where those pixels are.

    A pixel is noisy with REPEAT_LIMIT or more one-pixel flashes, or
    ISOLATED_LIMIT or more and no event of any other flash within
    ISOLATION_RADIUS, or — given `known`, an (n, 2) array of noisy-pixel
    positions from other files — any number, isolated, within SPOT_MATCH of
    one of them. Arguments are per event (flash row, pixel id, fixed-grid
    angles). Returns (per-flash mask, (m, 2) positions of the noisy pixels).
    """
    known = np.zeros((0, 2)) if known is None else np.asarray(known, "float64").reshape(-1, 2)
    pairs = np.unique(np.stack([flash, pixel]), axis=1)  # (flash, pixel) once
    single = np.bincount(pairs[0], minlength=n_flashes) == 1
    lone = single[pairs[0]]
    spots, inverse, count = np.unique(pairs[1][lone], return_inverse=True, return_counts=True)
    inverse = inverse.reshape(-1)
    if spots.size == 0:
        return np.zeros(n_flashes, bool), np.zeros((0, 2))
    of_spot = np.searchsorted(spots, pixel)  # events -> spot row (where it is one)
    is_lone = single[flash] & (spots[np.clip(of_spot, 0, spots.size - 1)] == pixel)
    n = spots.size
    cx = np.bincount(of_spot[is_lone], x[is_lone], minlength=n) / np.maximum(
        np.bincount(of_spot[is_lone], minlength=n), 1
    )
    cy = np.bincount(of_spot[is_lone], y[is_lone], minlength=n) / np.maximum(
        np.bincount(of_spot[is_lone], minlength=n), 1
    )
    noisy = count >= REPEAT_LIMIT
    candidate = (count >= ISOLATED_LIMIT) & ~noisy
    if known.size:
        match = np.hypot(cx[:, None] - known[:, 0], cy[:, None] - known[:, 1]) < SPOT_MATCH
        candidate |= match.any(axis=1) & ~noisy
    for k in np.flatnonzero(candidate):
        own = is_lone & (of_spot == k)  # this pixel's one-pixel flashes
        near = np.hypot(x[~own] - cx[k], y[~own] - cy[k]) < ISOLATION_RADIUS
        noisy[k] = not near.any()
    out = np.zeros(n_flashes, bool)
    out[pairs[0][lone][noisy[inverse]]] = True
    return out, np.stack([cx[noisy], cy[noisy]], axis=1)


def prepare(lcfa, sat, screen=True, noisy_spots=None):
    """Navigate and screen one file's events.

    Returns `(events, stats)`. `events` is None when nothing survives, else a
    dict of per-event arrays `x`, `y` (fixed-grid radians), `energy` (fJ),
    `flash` (row in the file's flash arrays), `pixel` (see `pixel_ids`), plus
    per-flash `area` (km^2).
    `stats["gridded"]` is a per-flash mask of the flashes that were kept and
    `stats["noisy_spots"]` the positions of the noisy pixels found (see
    `repeating_pixel_flashes`, which also takes `noisy_spots`).
    """
    n_flashes = int(np.asarray(lcfa["flash_id"]).size)
    stats = {
        "flashes": n_flashes,
        "flashes_gridded": 0,
        "flashes_degraded": 0,
        "flashes_out_of_order": 0,
        "flashes_outside_view": 0,
        "flashes_repeating_pixel": 0,
        "events": int(np.asarray(lcfa["event_lat"]).size),
        "events_gridded": 0,
        "gridded": np.zeros(n_flashes, bool),
        "noisy_spots": np.zeros((0, 2)),
    }
    if stats["events"] == 0 or n_flashes == 0:
        return None, stats

    group, has_group = _lookup(lcfa["event_parent_group_id"], lcfa["group_id"])
    flash, has_flash = _lookup(np.asarray(lcfa["group_parent_flash_id"])[group], lcfa["flash_id"])
    keep = has_group & has_flash  # orphans go

    x, y = fixed_grid_angles(lcfa["event_lon"], lcfa["event_lat"], GRIDS[sat][0])
    in_view = np.isfinite(x) & np.isfinite(y)
    in_view &= (np.abs(x) < FIELD_OF_VIEW) & (np.abs(y) < FIELD_OF_VIEW)
    outside = np.bincount(flash[keep & ~in_view], minlength=n_flashes) > 0
    flash_ok = ~outside
    stats["flashes_outside_view"] = int(outside.sum())

    keep &= in_view
    pixel = pixel_ids(x, y)

    flash_flag = np.asarray(lcfa["flash_quality_flag"])
    stats["flashes_degraded"] = int((flash_flag != 0).sum())
    if screen:
        out_of_order = np.isin(flash_flag, DROP_QUALITY)
        stats["flashes_out_of_order"] = int(out_of_order.sum())
        flash_ok &= ~out_of_order
        keep &= ~np.isin(np.asarray(lcfa["group_quality_flag"]), DROP_QUALITY)[group]
        of_group, known = _lookup(lcfa["group_parent_flash_id"], lcfa["flash_id"])
        flash_ok &= np.bincount(of_group[known], minlength=n_flashes) >= MIN_GROUPS_PER_FLASH
        repeating, stats["noisy_spots"] = repeating_pixel_flashes(
            flash[keep], pixel[keep], n_flashes, x[keep], y[keep], noisy_spots
        )
        stats["flashes_repeating_pixel"] = int((repeating & flash_ok).sum())
        flash_ok &= ~repeating

    keep &= flash_ok[flash]
    stats["events_gridded"] = int(keep.sum())
    if not keep.any():
        return None, stats
    stats["gridded"] = np.bincount(flash[keep], minlength=n_flashes) > 0
    stats["flashes_gridded"] = int(stats["gridded"].sum())
    events = {
        "x": x[keep],
        "y": y[keep],
        "energy": np.asarray(lcfa["event_energy"], "float64")[keep] * 1e15,  # J -> fJ
        "flash": flash[keep],
        "pixel": pixel[keep],
        "area": np.asarray(lcfa["flash_area"], "float64") / 1e6,  # m^2 -> km^2
    }
    return events, stats


def pixels(events):
    """Reduce events to GLM pixels: where each pixel is, the energy it saw, how
    many different flashes lit it and the smallest of those flashes."""
    _, pixel = np.unique(events["pixel"], return_inverse=True)
    pixel = pixel.reshape(-1)
    n = int(pixel.max()) + 1
    count = np.bincount(pixel, minlength=n)
    n_flashes = events["area"].size
    pairs = np.unique(pixel.astype("int64") * n_flashes + events["flash"])  # (pixel, flash) once
    of_pixel, of_flash = pairs // n_flashes, pairs % n_flashes
    smallest = np.full(n, np.inf)
    np.minimum.at(smallest, of_pixel, events["area"][of_flash])
    return {
        "x": np.bincount(pixel, events["x"], minlength=n) / count,
        "y": np.bincount(pixel, events["y"], minlength=n) / count,
        "energy": np.bincount(pixel, events["energy"], minlength=n),
        "flashes": np.bincount(of_pixel, minlength=n).astype("float64"),
        "min_area": smallest,
    }


def new_grids(sat):
    """Empty accumulators: (fed, toe, mfa); mfa is +inf where nothing has been seen."""
    _, _, _, cols, rows = GRIDS[sat]
    return (
        np.zeros((rows, cols), "float32"),
        np.zeros((rows, cols), "float32"),
        np.full((rows, cols), np.inf, "float32"),
    )


def accumulate(grids, pix, sat):
    """Split each pixel's rectangle over the grid cells it overlaps and add it
    to the accumulators, in place."""
    fed, toe, mfa = grids
    _, x0, y0, cols, rows = GRIDS[sat]
    w, h = footprint(pix["x"], pix["y"])
    # edges in cell units: column c spans [c, c + 1), row r likewise, north first
    left = (pix["x"] - w / 2 - x0) / SCALE + 0.5
    right = left + w / SCALE
    top = (y0 - pix["y"] - h / 2) / SCALE + 0.5
    bottom = top + h / SCALE
    span = np.arange(int(np.ceil(max(w.max(), h.max()) / SCALE)) + 1)

    col = np.floor(left).astype("int64")[:, None] + span
    row = np.floor(top).astype("int64")[:, None] + span
    over_x = np.clip(np.minimum(right[:, None], col + 1) - np.maximum(left[:, None], col), 0, None)
    over_y = np.clip(np.minimum(bottom[:, None], row + 1) - np.maximum(top[:, None], row), 0, None)
    over_x[(col < 0) | (col >= cols)] = 0.0
    over_y[(row < 0) | (row >= rows)] = 0.0

    share = over_y[:, :, None] * over_x[:, None, :]  # fraction of a CELL the pixel covers
    lit = share > MIN_OVERLAP
    which = np.nonzero(lit)[0]
    cell = (row[:, :, None] * cols + col[:, None, :])[lit]
    share = share[lit]
    cells_per_pixel = (w / SCALE) * (h / SCALE)
    np.add.at(fed.reshape(-1), cell, pix["flashes"][which] * share)
    np.add.at(toe.reshape(-1), cell, pix["energy"][which] * share / cells_per_pixel[which])
    np.minimum.at(mfa.reshape(-1), cell, pix["min_area"][which])


def grid(parts, sat, screen=True, with_stats=False):
    """(fed, toe, mfa) float32 arrays on the full-disk fixed grid for one LCFA
    dict or a list of them (a window). Files are gridded one at a time, as
    glmtools does: flash ids are only unique within a file, and a flash that
    spans two files is two flashes in L2.

    Noisy pixels found in any file of a window are screened in all of them
    (see SPOT_MATCH), so with screening a window is prepared twice.

    `fed` and `toe` are 0 and `mfa` NaN where there was no lightning. With
    `with_stats` also returns the summed screening counts and, for the last
    part, the per-flash `gridded` mask.
    """
    if isinstance(parts, dict):
        parts = [parts]
    spots = None
    if screen and len(parts) > 1:
        found = [prepare(lcfa, sat)[1]["noisy_spots"] for lcfa in parts]
        spots = np.concatenate(found) if found else None
    grids = new_grids(sat)
    total = {}
    for lcfa in parts:
        events, stats = prepare(lcfa, sat, screen=screen, noisy_spots=spots)
        stats.pop("noisy_spots")
        for key, value in stats.items():
            total[key] = value if key == "gridded" else total.get(key, 0) + value
        if events is not None:
            accumulate(grids, pixels(events), sat)
    fed, toe, mfa = grids
    mfa[~np.isfinite(mfa)] = np.nan
    return (fed, toe, mfa, total) if with_stats else (fed, toe, mfa)


# --------------------------------------------------------------------------- #
# Output.
# --------------------------------------------------------------------------- #


def scan_time(start):
    base = dt.datetime.strptime(start[:13], "%Y%j%H%M%S").replace(tzinfo=dt.UTC)
    return base + dt.timedelta(milliseconds=100 * int(start[13]))


def _iso(t):
    return t.isoformat().replace("+00:00", "Z")


def write_cog(path, fed, toe, mfa, sat):
    import rasterio

    with rasterio.open(
        path,
        "w",
        driver="COG",
        width=fed.shape[1],
        height=fed.shape[0],
        count=3,
        dtype="float32",
        nodata=float("nan"),
        crs=crs(sat),
        transform=transform(sat),
        compress="deflate",
        predictor=3,
        blocksize=512,
        overview_resampling="average",
    ) as dst:
        dst.write(np.where(fed > 0, fed, np.nan), 1)
        dst.write(np.where(toe > 0, toe, np.nan), 2)
        dst.write(mfa, 3)
        dst.set_band_description(1, "flash_extent_density")
        dst.set_band_description(2, "total_optical_energy_fJ")
        dst.set_band_description(3, "minimum_flash_area_km2")


def screening_properties(stats):
    return {
        "glm:flash_count": stats.get("flashes", 0),
        "glm:flashes_gridded": stats.get("flashes_gridded", 0),
        "glm:flashes_degraded": stats.get("flashes_degraded", 0),
        "glm:flashes_out_of_order": stats.get("flashes_out_of_order", 0),
        "glm:flashes_outside_view": stats.get("flashes_outside_view", 0),
        "glm:flashes_repeating_pixel": stats.get("flashes_repeating_pixel", 0),
        "glm:lightning_ellipsoid_m": list(LIGHTNING_ELLIPSOID),
        "glm:algorithm": ALGORITHM,
    }


def write_flashes(path, lcfa, sat, when, gridded):
    """The file's flashes as GeoParquet points. The geometry is the flash
    centroid moved from the lightning ellipsoid to the ground (GRS80) position
    on the same line of sight, so it lines up with the grid and with ABI
    imagery; `lcfa_longitude` / `lcfa_latitude` keep what the file said."""
    import geopandas
    import pyproj

    n = np.asarray(lcfa["flash_id"]).size
    base = np.datetime64(when.replace(tzinfo=None), "ms")

    def stamp(name):
        return base + (np.asarray(lcfa[name], "float64") * 1000).astype("timedelta64[ms]")

    lons = np.asarray(lcfa["flash_lon"], "float64")
    lats = np.asarray(lcfa["flash_lat"], "float64")
    if n:
        x, y = fixed_grid_angles(lons, lats, GRIDS[sat][0])
        ground_lon, ground_lat = pyproj.Proj(crs(sat))(x * H, y * H, inverse=True)
        ground_lon, ground_lat = np.asarray(ground_lon), np.asarray(ground_lat)
        off_disk = ~(np.isfinite(ground_lon) & np.isfinite(ground_lat))
        ground_lon = np.where(off_disk, lons, ground_lon)
        ground_lat = np.where(off_disk, lats, ground_lat)
    else:
        ground_lon, ground_lat = lons, lats
    frame = geopandas.GeoDataFrame(
        {
            "flash_id": np.asarray(lcfa["flash_id"]).astype("int64"),
            "time_first_event": stamp("flash_time_offset_of_first_event") if n else [],
            "time_last_event": stamp("flash_time_offset_of_last_event") if n else [],
            "energy_j": np.asarray(lcfa["flash_energy"], "float64"),
            "area_km2": np.asarray(lcfa["flash_area"], "float64") / 1e6,
            "quality_flag": np.asarray(lcfa["flash_quality_flag"]).astype("int16"),
            "gridded": np.asarray(gridded, bool),
            "longitude": ground_lon,
            "latitude": ground_lat,
            "lcfa_longitude": lons,
            "lcfa_latitude": lats,
        },
        geometry=geopandas.points_from_xy(ground_lon, ground_lat),
        crs="EPSG:4326",
    )
    frame.to_parquet(path, index=False, compression="zstd")


def write_outputs(tmp, out_id, lcfa, sat, when):
    fed, toe, mfa, stats = grid(lcfa, sat, with_stats=True)
    grid_name, flashes_name = f"{out_id}-grid.tif", f"{out_id}-flashes.parquet"
    write_cog(os.path.join(tmp, grid_name), fed, toe, mfa, sat)
    write_flashes(os.path.join(tmp, flashes_name), lcfa, sat, when, stats.pop("gridded"))
    stats["cells"] = int((fed > 0).sum())
    stats["max_fed"] = float(fed.max())
    return grid_name, flashes_name, stats


# --------------------------------------------------------------------------- #
# MODE = "file": one item per 20-second LCFA file.
# --------------------------------------------------------------------------- #


def main():
    import boto3

    s3 = boto3.client("s3")
    bucket = os.environ["STAC_HIGHER_OUTPUT_BUCKET"]
    prefix = os.environ["STAC_HIGHER_OUTPUT_PREFIX"]
    manifest = json.loads(
        s3.get_object(Bucket=bucket, Key=os.environ["STAC_HIGHER_INPUT_MANIFEST"])["Body"].read()
    )
    print(f"batch {manifest['batch_id']}: {len(manifest['items'])} item(s)")
    for entry in manifest["items"]:
        source = entry["item"]
        asset = next(iter(entry["assets"].values()))
        name = (asset.get("href") or "").split("?", 1)[0].rsplit("/", 1)[-1]
        m = NAME.search(name) or NAME.search(source["id"])
        if not m or m["sat"] not in GRIDS:
            print(f"  skip {source['id']}")
            continue
        when = scan_time(m["start"])
        out_id = f"{m['sat']}_GLM_s{m['start']}_grid"
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "lcfa.nc")
            s3.download_file(asset["bucket"], asset["key"], path)
            lcfa = read_lcfa(path)
            grid_name, flashes_name, stats = write_outputs(tmp, out_id, lcfa, m["sat"], when)
            for filename in (grid_name, flashes_name):
                s3.upload_file(os.path.join(tmp, filename), bucket, f"{prefix}{filename}")
        item = {
            "type": "Feature",
            "stac_version": "1.0.0",
            "id": out_id,
            "collection": OUTPUT_COLLECTION,
            "geometry": source["geometry"],
            "properties": {
                "datetime": _iso(when),
                "start_datetime": _iso(when),
                "end_datetime": _iso(when + dt.timedelta(seconds=20)),
                "platform": source["properties"].get("platform"),
                "instruments": ["glm"],
                **screening_properties(stats),
                "glm:lit_cells": stats["cells"],
            },
            "assets": {
                "grid": {
                    "href": grid_name,
                    "type": "image/tiff; application=geotiff; profile=cloud-optimized",
                    "roles": ["data"],
                    "title": "Flash extent density, total optical energy, minimum flash area",
                },
                "flashes": {
                    "href": flashes_name,
                    "type": "application/vnd.apache.parquet",
                    "roles": ["data"],
                    "title": "Flashes (GeoParquet)",
                },
            },
            "links": [],
        }
        if source.get("bbox"):
            item["bbox"] = source["bbox"]
        s3.put_object(Bucket=bucket, Key=f"{prefix}{out_id}.json", Body=json.dumps(item).encode())
        print(f"  -> {out_id}: {stats}")


# --------------------------------------------------------------------------- #
# MODE = "1min" / "5min": one item per window (fan-in by S3 key).
#
# The source collection must be COPY mode. A run is triggered by every LCFA
# item; it acts only on the LAST 20-second file of a window, lists the source
# collection's canonical prefix for that window's files and grids them
# together. One item per window: a 3-band COG (FED, TOE, MFA).
# --------------------------------------------------------------------------- #

FILE_SECONDS = 20
#: mode -> (window minutes, fewest files a window is published with). Files
#: that have not been stored when the last one triggers the run are missed for
#: good, so a short window tolerates one missing file and says so in
#: `glm:files`; its counts are then low by a third.
WINDOWS = {"1min": (1, 2), "5min": (5, 13)}


def window_of(when, minutes=5):
    start = when.replace(minute=when.minute - when.minute % minutes, second=0, microsecond=0)
    return start, start + dt.timedelta(minutes=minutes)


def is_last_file(when, minutes=5):
    """Whether the file starting at `when` is the last of its window."""
    return when + dt.timedelta(seconds=FILE_SECONDS) >= window_of(when, minutes)[1]


def window_prefixes(stem, begin, minutes):
    """One key prefix per minute of the window (file names carry the minute)."""
    return [
        f"{stem}{(begin + dt.timedelta(minutes=minute)).strftime('%Y%j%H%M')}"
        for minute in range(minutes)
    ]


def window_main(mode):
    import boto3

    minutes, min_files = WINDOWS[mode]
    expected = minutes * 60 // FILE_SECONDS
    s3 = boto3.client("s3")
    out_bucket = os.environ["STAC_HIGHER_OUTPUT_BUCKET"]
    prefix = os.environ["STAC_HIGHER_OUTPUT_PREFIX"]
    manifest = json.loads(
        s3.get_object(Bucket=out_bucket, Key=os.environ["STAC_HIGHER_INPUT_MANIFEST"])[
            "Body"
        ].read()
    )
    print(f"batch {manifest['batch_id']}: {len(manifest['items'])} item(s)")
    windows = {}
    for entry in manifest["items"]:
        source = entry["item"]
        asset = next(iter(entry["assets"].values()))
        m = NAME.search(source["id"])
        if not m or m["sat"] not in GRIDS or asset.get("staged"):
            continue  # reference-mode items cannot be listed as siblings
        when = scan_time(m["start"])
        if not is_last_file(when, minutes):
            continue
        root = asset["key"].split(source["id"], 1)[0]
        windows[(m["sat"], window_of(when, minutes)[0])] = (asset["bucket"], root, source)

    for (sat, begin), (bucket, root, source) in sorted(windows.items()):
        end = begin + dt.timedelta(minutes=minutes)
        keys = []
        for key_prefix in window_prefixes(f"{root}OR_GLM-L2-LCFA_{sat}_s", begin, minutes):
            pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=key_prefix)
            keys += [
                o["Key"] for p in pages for o in p.get("Contents", []) if o["Key"].endswith(".nc")
            ]
        if len(keys) < min_files:
            print(f"  window {begin:%H:%M}: only {len(keys)}/{expected} files, skipping")
            continue
        out_id = f"{sat}_GLM_{begin:%Y%m%dT%H%M}_{mode}"
        name = f"{out_id}.tif"
        with tempfile.TemporaryDirectory() as tmp:
            parts = []
            for n, key in enumerate(sorted(keys)):
                path = os.path.join(tmp, f"{n}.nc")
                s3.download_file(bucket, key, path)
                parts.append(read_lcfa(path))
                os.remove(path)
            fed, toe, mfa, stats = grid(parts, sat, with_stats=True)
            out = os.path.join(tmp, name)
            write_cog(out, fed, toe, mfa, sat)
            s3.upload_file(out, out_bucket, f"{prefix}{name}")
        item = {
            "type": "Feature",
            "stac_version": "1.0.0",
            "id": out_id,
            "collection": OUTPUT_COLLECTION,
            "geometry": source["geometry"],
            "bbox": source.get("bbox"),
            "properties": {
                "datetime": _iso(end),
                "start_datetime": _iso(begin),
                "end_datetime": _iso(end),
                "platform": source["properties"].get("platform"),
                "instruments": ["glm"],
                "glm:files": len(keys),
                "glm:files_expected": expected,
                **screening_properties(stats),
                "glm:lit_cells": int((fed > 0).sum()),
                "glm:max_flash_extent_density": float(fed.max()),
            },
            "assets": {
                "grid": {
                    "href": name,
                    "type": "image/tiff; application=geotiff; profile=cloud-optimized",
                    "roles": ["data"],
                    "title": f"{minutes}-minute flash extent density, optical energy,"
                    " minimum flash area",
                }
            },
            "links": [
                {
                    "rel": "derived_from",
                    "type": "application/geo+json",
                    "href": f"/collections/{source['collection']}/items/{k.split('/')[-2]}",
                }
                for k in sorted(keys)
            ],
        }
        s3.put_object(
            Bucket=out_bucket, Key=f"{prefix}{out_id}.json", Body=json.dumps(item).encode()
        )
        print(
            f"  -> {out_id}: {len(keys)} files, {int((fed > 0).sum())} lit cells,"
            f" max FED {fed.max():.1f}"
        )


if __name__ == "__main__":
    if MODE in WINDOWS:
        window_main(MODE)
    else:
        main()
