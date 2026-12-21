"""noaa-goes-fire — active-fire detections from GOES ABI **L1b**.

What it proves (the "sibling and history" pattern, current functionality only):

* The source collection ingests four L1b band files per scan (C06 2.2 um,
  C07 3.9 um, C14 11.2 um, C15 12.3 um) in COPY mode, one item per file.
* A run is triggered by ANY of those items. It lists its source collection's
  canonical prefix (`assets/{collection}/`), which the run credentials allow,
  to find the SIBLING bands of the same scan by the `_sYYYYDDDHHMMSSt` token.
  An incomplete scan writes nothing; the last band to land completes it.
* The same listing finds the PREVIOUS scan's C07 file, to tell a one-scan
  transient from something that was already warm five minutes earlier.

The detection is a contextual 3.9/11.2 um test after the shape of the NOAA
FDC algorithm, without its ancillary inputs (no land/water, land-cover or
solar-farm mask, no weather model, no 12-hour history: GitHub #347). The
2.2 um band stands in for NOAA's 0.64 um band to screen cloud and sun glint,
and at night it sees a fire's own glow. `detect()` states every rule;
`validation/score_fire.py` scores it against NOAA's ABI-L2-FDCC and the
README has the numbers. Outputs, per scan: a categorical fire-mask COG in
the native fixed-grid projection, and a GeoParquet table of fire pixels with
fire radiative power.

Runs as `inline_python` on the `stactools` platform image (netCDF4, pyproj,
rasterio, geopandas, pyarrow).
"""

import datetime as dt
import json
import math
import os
import re
import tempfile

import numpy as np

OUTPUT_COLLECTION = "__OUTPUT_COLLECTION__"
REFLECTIVE_BAND = "C06"  # 2.2 um, native 2 km: see README "Why band 6"
BANDS = ("C07", "C14", "C15", REFLECTIVE_BAND)
NAME = re.compile(
    r"OR_ABI-L1b-Rad(?P<scene>C|F|M\d)-M(?P<mode>\d)(?P<band>C\d\d)_(?P<sat>G\d\d)_s(?P<start>\d{14})"
)

# mask classes
NO_FIRE, FIRE_LOW, FIRE_NOMINAL, FIRE_HIGH, CLOUD, NODATA = 0, 1, 2, 3, 100, 255
CONFIDENCE = np.array(["low", "nominal", "high"])  # mask classes 1, 2, 3
KNOWN_HEAT = 4  # a detection at a known persistent non-fire heat source (KNOWN_HEAT_SOURCES)
WINDOW_RADIUS = 7  # 15 x 15 pixels = 30 km at nadir
CLOUD_BT14_K = 265.0  # the cold-cloud threshold over warm ground; it never rises above this
CLEAR_BLOCK = 50  # pixels (100 km): the block over which the clear-ground temperature is taken
CLEAR_PERCENTILE = 90.0  # of 11.2 um in a block: the warmest ten percent is taken as clear ground
CLOUD_BELOW_CLEAR_K = 20.0  # cold cloud: this much colder at 11.2 um than the clear ground
COLDEST_CLOUD_TEST_K = 230.0  # the cold-cloud threshold never falls below this
MIN_BT7_ABOVE_CLEAR_K = 15.0  # 3.9 um minimum over cold ground: the clear-ground 11.2 um + this
BRIGHT_REFLECTANCE = 0.30  # 2.2 um reflectance (sun-angle corrected) of a cloud
MIN_BT7_NIGHT_K, MIN_BT7_DAY_K = 285.0, 295.0
MIN_DIFF_K = 4.0
CONTEXT_FLOOR_K = 6.0
SIGMAS_BT7, SIGMAS_DIFF = 3.0, 3.5
STRONG_K = 20.0  # a 3.9 um excess this large overrides the cloud-edge tests
COLDER_11_K = 3.0
CLOUDY_NEIGHBOURS = 8  # of the 25 pixels of the surrounding 5 x 5
REFLECTED_SLOPE = 150.0  # K of 3.9 - 11.2 um excess per unit of 2.2 um reflectance
GLINT_DEG = 10.0
NIGHT_GLOW = 0.004  # 2.2 um reflectance factor a fire's own emission reaches at night
PERSIST_SHARE = 0.3  # of the excess, already there in the previous scan


# --------------------------------------------------------------------------- #
# reading L1b
# --------------------------------------------------------------------------- #


def read_l1b(path):
    """Brightness temperature (K, float32, NaN = fill) + grid description."""
    import netCDF4

    with netCDF4.Dataset(path) as nc:
        nc.set_auto_maskandscale(True)
        rad = np.ma.filled(nc["Rad"][:].astype("float32"), np.nan)
        fk1, fk2 = float(nc["planck_fk1"][0]), float(nc["planck_fk2"][0])
        bc1, bc2 = float(nc["planck_bc1"][0]), float(nc["planck_bc2"][0])
        with np.errstate(invalid="ignore", divide="ignore"):
            bt = (fk2 / np.log(fk1 / np.where(rad > 0, rad, np.nan) + 1.0) - bc1) / bc2
        proj = nc["goes_imager_projection"]
        x, y = nc["x"], nc["y"]
        grid = {
            "h": float(proj.perspective_point_height),
            "lon_0": float(proj.longitude_of_projection_origin),
            "a": float(proj.semi_major_axis),
            "b": float(proj.semi_minor_axis),
            "sweep": str(proj.sweep_angle_axis),
            "x_scale": float(x.scale_factor),
            "x_offset": float(x.add_offset),
            "y_scale": float(y.scale_factor),
            "y_offset": float(y.add_offset),
            "shape": rad.shape,
            "planck": (fk1, fk2, bc1, bc2),
        }
    return bt.astype("float32"), grid


def read_reflectance(path, shape):
    """Reflectance factor (Rad x kappa0: NOT divided by the cosine of the sun
    angle; float32, NaN = fill) of a reflective band, block-averaged onto the
    2 km grid `shape` when the band is finer (1 km or 0.5 km)."""
    import netCDF4

    with netCDF4.Dataset(path) as nc:
        nc.set_auto_maskandscale(True)
        refl = np.ma.filled(nc["Rad"][:].astype("float32"), np.nan) * float(nc["kappa0"][0])
    return block_mean(refl, shape)


def block_mean(a, shape):
    """`a` averaged over whole blocks onto `shape` (NaN where a block has no data)."""
    if a.shape == tuple(shape):
        return a.astype("float32")
    fr, fc = a.shape[0] // shape[0], a.shape[1] // shape[1]
    if fr < 1 or (fr * shape[0], fc * shape[1]) != a.shape or fr != fc:
        raise ValueError(f"cannot average {a.shape} onto {tuple(shape)}")
    blocks = a.reshape(shape[0], fr, shape[1], fc)
    ok = np.isfinite(blocks)
    n = ok.sum(axis=(1, 3))
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = np.where(ok, blocks, 0.0).sum(axis=(1, 3)) / n
    return np.where(n > 0, mean, np.nan).astype("float32")


def grid_crs(grid):
    return (
        f"+proj=geos +h={grid['h']} +lon_0={grid['lon_0']} +sweep={grid['sweep']}"
        f" +a={grid['a']} +b={grid['b']} +units=m +no_defs"
    )


def grid_transform(grid):
    """Affine (metres) for the fixed grid: x/y are pixel-CENTRE scan angles."""
    from rasterio.transform import Affine

    h = grid["h"]
    dx, dy = grid["x_scale"] * h, grid["y_scale"] * h  # dy negative
    return Affine(dx, 0.0, grid["x_offset"] * h - dx / 2, 0.0, dy, grid["y_offset"] * h - dy / 2)


def lonlat(grid):
    """Per-pixel lon/lat (float32, NaN off the Earth's disk)."""
    import pyproj

    rows, cols = grid["shape"]
    h = grid["h"]
    xs = (grid["x_offset"] + grid["x_scale"] * np.arange(cols)) * h
    ys = (grid["y_offset"] + grid["y_scale"] * np.arange(rows)) * h
    xx, yy = np.meshgrid(xs, ys)
    lon, lat = pyproj.Proj(grid_crs(grid))(xx, yy, inverse=True)
    bad = ~np.isfinite(lon) | ~np.isfinite(lat) | (np.abs(lat) > 90)
    lon, lat = np.where(bad, np.nan, lon), np.where(bad, np.nan, lat)
    return lon.astype("float32"), lat.astype("float32")


def solar_zenith(lon, lat, when):
    """Solar zenith (degrees), NOAA low-precision formulae."""
    day = when.timetuple().tm_yday
    hour = when.hour + when.minute / 60.0 + when.second / 3600.0
    g = 2.0 * math.pi / 365.0 * (day - 1 + (hour - 12.0) / 24.0)
    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(g)
        - 0.032077 * math.sin(g)
        - 0.014615 * math.cos(2 * g)
        - 0.040849 * math.sin(2 * g)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(g)
        + 0.070257 * math.sin(g)
        - 0.006758 * math.cos(2 * g)
        + 0.000907 * math.sin(2 * g)
        - 0.002697 * math.cos(3 * g)
        + 0.001480 * math.sin(3 * g)
    )
    minutes = when.hour * 60.0 + when.minute + when.second / 60.0
    ha = np.radians((minutes + eqtime + 4.0 * lon) / 4.0 - 180.0)
    lat_r = np.radians(lat)
    cos_z = np.sin(lat_r) * math.sin(decl) + np.cos(lat_r) * math.cos(decl) * np.cos(ha)
    return np.degrees(np.arccos(np.clip(cos_z, -1.0, 1.0))).astype("float32")


def glint_angle(lon, lat, when, grid):
    """Degrees between the satellite's line of sight and the mirror
    reflection of the sun off a level surface: small means sun glint."""
    day = when.timetuple().tm_yday
    hour = when.hour + when.minute / 60.0 + when.second / 3600.0
    g = 2.0 * math.pi / 365.0 * (day - 1 + (hour - 12.0) / 24.0)
    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(g)
        - 0.032077 * math.sin(g)
        - 0.014615 * math.cos(2 * g)
        - 0.040849 * math.sin(2 * g)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(g)
        + 0.070257 * math.sin(g)
        - 0.006758 * math.cos(2 * g)
        + 0.000907 * math.sin(2 * g)
        - 0.002697 * math.cos(3 * g)
        + 0.001480 * math.sin(3 * g)
    )
    subsolar = math.radians(-(hour * 60.0 + eqtime - 720.0) / 4.0)
    sun = (
        math.cos(decl) * math.cos(subsolar),
        math.cos(decl) * math.sin(subsolar),
        math.sin(decl),
    )
    lam, phi = np.radians(lon.astype("float64")), np.radians(lat.astype("float64"))
    up = np.stack([np.cos(phi) * np.cos(lam), np.cos(phi) * np.sin(lam), np.sin(phi)])
    a, e2 = grid["a"], 1.0 - grid["b"] ** 2 / grid["a"] ** 2
    n = a / np.sqrt(1.0 - e2 * np.sin(phi) ** 2)
    ground = np.stack([up[0] * n, up[1] * n, up[2] * n * (1.0 - e2)])
    sat_lon, sat_r = math.radians(grid["lon_0"]), grid["h"] + a
    view = np.stack(
        [sat_r * math.cos(sat_lon) - ground[0], sat_r * math.sin(sat_lon) - ground[1], -ground[2]]
    )
    view /= np.sqrt((view * view).sum(axis=0))
    up_dot_sun = up[0] * sun[0] + up[1] * sun[1] + up[2] * sun[2]
    mirror = 2.0 * up_dot_sun * up - np.array(sun).reshape(3, 1, 1)
    cos_g = (view * mirror).sum(axis=0)
    return np.degrees(np.arccos(np.clip(cos_g, -1.0, 1.0))).astype("float32")


def pixel_area_m2(grid, lon=None, lat=None):
    """Ground area of each fixed-grid pixel (m^2, NaN off the disk): the
    parallelogram spanned by the steps to the neighbouring pixel centres."""
    if lon is None or lat is None:
        lon, lat = lonlat(grid)
    a, b = grid["a"], grid["b"]
    lam, phi = np.radians(lon.astype("float64")), np.radians(lat.astype("float64"))
    e2 = 1.0 - (b * b) / (a * a)
    n = a / np.sqrt(1.0 - e2 * np.sin(phi) ** 2)
    xyz = np.stack(
        [n * np.cos(phi) * np.cos(lam), n * np.cos(phi) * np.sin(lam), n * (1 - e2) * np.sin(phi)]
    )
    along_rows, along_cols = np.gradient(xyz, axis=1), np.gradient(xyz, axis=2)
    cross = np.cross(along_rows, along_cols, axis=0)
    return np.sqrt((cross * cross).sum(axis=0)).astype("float32")


SIGMA = 5.670374e-8  # W m-2 K-4
#: Wooster et al. (2003): between ~600 and 1500 K a black body's 3.9 um
#: radiance is close to FRP_A * T^4 (W m-2 sr-1 um-1 K-4, GOES-R ABI band 7).
FRP_A = 3.0e-9
PLANCK_C1 = 1.191042e-5  # mW m-2 sr-1 (cm-1)-4


def radiance_3p9(bt, grid):
    """Band 7 spectral radiance (W m-2 sr-1 um-1) for brightness temperature
    `bt`, from the file's own Planck constants."""
    fk1, fk2, bc1, bc2 = grid["planck"]
    wavenumber = (fk1 / PLANCK_C1) ** (1.0 / 3.0)  # cm-1
    with np.errstate(invalid="ignore", over="ignore"):
        per_wavenumber = fk1 / np.expm1(fk2 / (bc1 + bc2 * np.asarray(bt, dtype="float64")))
    return per_wavenumber * 1e-3 * wavenumber**2 / 1e4


def fire_radiative_power(bt7, bg_bt7, area_m2, grid):
    """Fire radiative power per pixel (MW), the MIR radiance method:

        FRP = pixel area x (sigma / a) x (L_3.9 - L_3.9 background)

    Limits: no atmospheric correction (so biased low, more at large view
    angles); the background is the window mean used by the detection; band 7
    saturates near 411 K, so the largest fires are under-reported; a pixel
    with no usable background gets NaN.
    """
    excess = radiance_3p9(bt7, grid) - radiance_3p9(bg_bt7, grid)
    frp = np.asarray(area_m2, dtype="float64") * (SIGMA / FRP_A) * excess * 1e-6
    return np.where(frp > 0, frp, 0.0 * frp).astype("float32")


# --------------------------------------------------------------------------- #
# detection
# --------------------------------------------------------------------------- #


def _box(a, r):
    """Sum over a (2r+1)^2 window, zero-padded, via an integral image."""
    p = np.pad(a.astype("float64"), ((r + 1, r), (r + 1, r)))
    c = p.cumsum(0).cumsum(1)
    k = 2 * r + 1
    return c[k:, k:] - c[:-k, k:] - c[k:, :-k] + c[:-k, :-k]


def background(values, ok, r=WINDOW_RADIUS):
    """Mean and std of `values` over the valid background pixels around each
    pixel (the pixel's own 3x3 neighbourhood excluded), NaN where fewer than a
    quarter of the window is usable."""
    v = np.where(ok, values, 0.0)
    n = _box(ok, r) - _box(ok, 1)
    s = _box(v, r) - _box(v, 1)
    s2 = _box(v * v, r) - _box(v * v, 1)
    enough = n >= 0.25 * ((2 * r + 1) ** 2 - 9)
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = np.where(enough, s / n, np.nan)
        std = np.sqrt(np.clip(np.where(enough, s2 / n - mean * mean, np.nan), 0, None))
    return mean.astype("float32"), std.astype("float32")


def day_weight(sza):
    """How much of the DAY thresholds applies: 1 for sun angles up to 80
    degrees, 0 from 90 degrees on, and in between proportional to the cosine
    of the sun angle, as the sunlight reflected at 3.9 um is."""
    with np.errstate(invalid="ignore"):
        w = np.cos(np.radians(sza)) / math.cos(math.radians(80.0))
    return np.clip(np.nan_to_num(w, nan=0.0), 0.0, 1.0).astype("float32")


def blend(night, day, w):
    """A threshold that moves from its night value to its day value with `w`."""
    return night + (day - night) * w


def max3(a):
    """Largest finite value on each pixel and its 8 neighbours (NaN if none)."""
    p = np.pad(a, 1, constant_values=np.nan)
    out = np.full(a.shape, np.nan, dtype="float32")
    rows, cols = a.shape
    for dr in range(3):
        for dc in range(3):
            out = np.fmax(out, p[dr : dr + rows, dc : dc + cols])
    return out


# Persistent heat sources that are not fires (gas flares, industry, ...): the
# pixel centres (lon, lat) where this detection fired again and again while
# NOAA's FDC, which has a land-cover mask, called no fire within one pixel.
# A detection on or next to one is kept but flagged `persistent_hotspot` and
# mapped to KNOWN_HEAT instead of a fire class. GENERATED, do not edit by
# hand: the rebuild command and the criteria are in the header line.
# BEGIN KNOWN_HEAT_SOURCES
# 2 pixels from --sample history (scan days 2026222, 2026224, 2026348,
# 2026350): >= 6 scans on >= 2 days, never NOAA fire. Rebuild: python -m
# pipeline.demo.noaa_products.validation.score_fire --sample history --cache
# DIR --build-known-heat
KNOWN_HEAT_SOURCES = (
    (-115.2520, 28.0808),
    (-115.2199, 28.0791),
)  # fmt: skip
# END KNOWN_HEAT_SOURCES


def known_heat_mask(grid, sources=None):
    """True on and next to the pixels of `sources` (default
    KNOWN_HEAT_SOURCES) on this scan's fixed grid."""
    sources = KNOWN_HEAT_SOURCES if sources is None else sources
    mask = np.zeros(grid["shape"], dtype=bool)
    if not len(sources):
        return mask
    import pyproj

    lon, lat = np.asarray(sources, dtype="float64").T
    x, y = pyproj.Proj(grid_crs(grid))(lon, lat)
    h = grid["h"]
    with np.errstate(invalid="ignore"):
        col = np.rint((x / h - grid["x_offset"]) / grid["x_scale"])
        row = np.rint((y / h - grid["y_offset"]) / grid["y_scale"])
    rows, cols = grid["shape"]
    ok = np.isfinite(col) & np.isfinite(row)
    row, col = row[ok].astype("int64"), col[ok].astype("int64")
    for dr in (-1, 0, 1):
        for dc in (-1, 0, 1):
            r, c = row + dr, col + dc
            inside = (r >= 0) & (r < rows) & (c >= 0) & (c < cols)
            mask[r[inside], c[inside]] = True
    return mask


def clear_reference(bt14, valid, block=CLEAR_BLOCK):
    """A smooth estimate of the CLEAR-ground 11.2 um temperature (K) around
    each pixel, taken from the scan itself: the CLEAR_PERCENTILE of valid
    pixels in each `block` x `block` tile, then the warmest of the tile and
    its 8 neighbours (so a tile that is all cloud borrows from a clear one
    next to it). NaN where no tile nearby has enough valid pixels."""
    rows, cols = bt14.shape
    nr, nc = -(-rows // block), -(-cols // block)
    padded = np.full((nr * block, nc * block), np.nan, dtype="float32")
    padded[:rows, :cols] = np.where(valid, bt14, np.nan)
    tiles = padded.reshape(nr, block, nc, block).transpose(0, 2, 1, 3).reshape(nr, nc, -1)
    enough = np.isfinite(tiles).sum(axis=-1) >= 0.1 * block * block
    ref = np.full((nr, nc), np.nan, dtype="float32")
    if enough.any():
        ref[enough] = np.nanpercentile(tiles[enough], CLEAR_PERCENTILE, axis=-1)
    ref = max3(ref)
    return np.repeat(np.repeat(ref, block, axis=0), block, axis=1)[:rows, :cols]


def cold_cloud_threshold(clear, w):
    """The 11.2 um temperature under which a pixel is cold cloud.

    By day it is CLOUD_BT14_K: sunlit ice cloud is bright at 3.9 um and
    dark at 2.2 um, so only its cold top gives it away. At night a cloud
    cannot look hot at 3.9 um, and the threshold follows the scene: over
    cold ground it drops to CLOUD_BELOW_CLEAR_K under the clear-ground
    temperature (never below COLDEST_CLOUD_TEST_K), so a cold winter night
    is not all cloud. Blended by the day weight across the terminator;
    unknown clear ground keeps CLOUD_BT14_K."""
    with np.errstate(invalid="ignore"):
        scene = np.clip(clear - CLOUD_BELOW_CLEAR_K, COLDEST_CLOUD_TEST_K, CLOUD_BT14_K)
    scene = np.where(np.isfinite(clear), scene, CLOUD_BT14_K)
    return blend(scene, CLOUD_BT14_K, w).astype("float32")


def min_bt7(clear, w):
    """The 3.9 um temperature a fire pixel must exceed: MIN_BT7_NIGHT_K /
    MIN_BT7_DAY_K blended by the day weight, lowered over cold ground to the
    clear-ground 11.2 um temperature + MIN_BT7_ABOVE_CLEAR_K (+ the day-night
    difference by day)."""
    fixed = blend(MIN_BT7_NIGHT_K, MIN_BT7_DAY_K, w)
    scene = clear + MIN_BT7_ABOVE_CLEAR_K + (MIN_BT7_DAY_K - MIN_BT7_NIGHT_K) * w
    return np.where(np.isfinite(clear), np.minimum(fixed, scene), fixed).astype("float32")


def context(bt7, bt14, sza, refl=None):
    """What every test needs: validity, the day weight, the cloud mask and
    each pixel's clear-background statistics.

    The background leaves out cloud and "background fires" (MODIS-style:
    clearly hot pixels, 3.9 um above 310 K at night / 325 K by day and 10 /
    20 K above 11.2 um). Where the 15 x 15 window has too few clear pixels
    the statistics come from a 31 x 31 window instead.
    """
    valid = np.isfinite(bt7) & np.isfinite(bt14) & np.isfinite(sza)
    w = day_weight(sza)
    clear = clear_reference(bt14, valid)
    cold = cold_cloud_threshold(clear, w)
    with np.errstate(invalid="ignore", divide="ignore"):
        d = bt7 - bt14
        cloud = valid & (bt14 < cold)
        if refl is not None:
            cos = np.cos(np.radians(sza))
            lit = np.isfinite(refl) & (cos > 0.1)
            cloud |= valid & lit & (refl > BRIGHT_REFLECTANCE * cos)
            refl0 = np.where(np.isfinite(refl), refl, 0.0).astype("float32")
        hot = valid & (bt7 > blend(310.0, 325.0, w)) & (d > blend(10.0, 20.0, w))
    bg_ok = valid & ~cloud & ~hot
    out = {"valid": valid, "w": w, "d": d, "cloud": cloud, "clear": clear, "cold": cold}
    fields = {"m7": bt7, "md": d, "m14": bt14}
    if refl is not None:
        fields["mr"] = refl0
    near = {k: background(v, bg_ok) for k, v in fields.items()}
    need_wide = ~np.isfinite(near["m7"][0]) & valid
    wide = (
        {k: background(v, bg_ok, 2 * WINDOW_RADIUS + 1) for k, v in fields.items()}
        if need_wide.any()
        else near
    )
    for k in fields:
        mean = np.where(need_wide, wide[k][0], near[k][0])
        std = np.where(need_wide, wide[k][1], near[k][1])
        out[k], out["s" + k[1:]] = mean.astype("float32"), std.astype("float32")
    if refl is not None:
        out["refl"] = refl0
    return out


def detect(bt7, bt14, bt15, sza, bt7_prev=None, refl=None, glint=None, known_heat=None):
    """Fire mask (uint8) and a dict of per-fire-pixel columns.

    A pixel is a fire when ALL of these hold (K = kelvin; "background" is the
    clear 15 x 15 window of `context`; day and night values are blended by
    `day_weight` across the terminator, never switched):

    1. hot enough to consider: 3.9 um above 285 K (night) / 295 K (day), and
       at least 4 K above 11.2 um, and not cold cloud;
    2. contextual: both the 3.9 um temperature and the 3.9 - 11.2 um
       difference stand above the background by 6 K and by 3 / 3.5 standard
       deviations;
    3. not reflected sunlight (needs `refl`, 2.2 um): the excess in the
       difference is more than REFLECTED_SLOPE x the pixel's excess 2.2 um
       reflectance. Cloud and glint brighten 2.2 um far more per kelvin at
       3.9 um than a fire does;
    4. not sun glint (needs `glint`): glint angle of 10 degrees or more while
       the sun is up.

    and, unless the 3.9 um excess is STRONG (over 20 K), also:

    5. not a cloud edge: at most 3 K colder than the background at 11.2 um,
       and at most 8 cloudy pixels in the surrounding 5 x 5.

    `bt7_prev` (the previous scan) marks one-scan transients: a detection
    that is not strong and whose neighbourhood was not already warm five
    minutes earlier is kept, flagged `persistent = False`, at low confidence.

    `known_heat` (see `known_heat_mask`) marks pixels next to a known
    persistent non-fire heat source: a detection there stays in the table,
    flagged `persistent_hotspot`, but the mask gives it KNOWN_HEAT.
    """
    c = context(bt7, bt14, sza, refl)
    valid, w, d, cloud = c["valid"], c["w"], c["d"], c["cloud"]
    split = bt14 - bt15 if bt15 is not None else np.full_like(bt14, np.nan)
    cloudy_neighbours = _box(cloud, 2)
    with np.errstate(invalid="ignore"):
        k7, kd, k14 = bt7 - c["m7"], d - c["md"], bt14 - c["m14"]
        strong = k7 > STRONG_K
        fire = (
            valid
            & (bt14 >= c["cold"])
            & (bt7 > min_bt7(c["clear"], w))
            & (d > MIN_DIFF_K)
            & (k7 > np.maximum(SIGMAS_BT7 * c["s7"], CONTEXT_FLOOR_K))
            & (kd > np.maximum(SIGMAS_DIFF * c["sd"], CONTEXT_FLOOR_K))
            & (strong | ((k14 > -COLDER_11_K) & (cloudy_neighbours <= CLOUDY_NEIGHBOURS)))
        )
        glow = np.zeros(bt7.shape, dtype=bool)
        if refl is not None:
            excess = c["refl"] - c["mr"]
            fire &= (w == 0) | (kd > REFLECTED_SLOPE * excess)
            glow = (w == 0) & (c["refl"] > NIGHT_GLOW)
        if glint is not None:
            fire &= ~((glint < GLINT_DEG) & (sza < 90.0))
        persistent = np.ones(bt7.shape, dtype=bool)
        if bt7_prev is not None and bt7_prev.shape == bt7.shape:
            warm_before = max3(bt7_prev) - c["m7"]
            persistent = strong | ~np.isfinite(warm_before) | (warm_before > PERSIST_SHARE * k7)
        high = fire & ((strong & (kd > STRONG_K)) | (glow & persistent))
        low = fire & ~high & (~persistent | (cloudy_neighbours > 0))
    mask = np.full(bt7.shape, NO_FIRE, dtype="uint8")
    mask[~valid] = NODATA
    mask[cloud] = CLOUD
    mask[fire] = FIRE_NOMINAL
    mask[low] = FIRE_LOW
    mask[high] = FIRE_HIGH
    confidence = mask.copy()
    hotspot = fire & known_heat if known_heat is not None else np.zeros(bt7.shape, dtype=bool)
    mask[hotspot] = KNOWN_HEAT

    rows, cols = np.nonzero(fire)
    table = {
        "row": rows.astype("int32"),
        "col": cols.astype("int32"),
        "confidence": CONFIDENCE[confidence[rows, cols].astype("int8") - 1],
        "bt_3p9_k": bt7[rows, cols],
        "bt_11p2_k": bt14[rows, cols],
        "bt_diff_k": d[rows, cols],
        "bg_bt_3p9_k": c["m7"][rows, cols],
        "bg_bt_diff_k": c["md"][rows, cols],
        "split_window_k": split[rows, cols],
        "solar_zenith_deg": sza[rows, cols],
        "persistent": persistent[rows, cols],
        "persistent_hotspot": hotspot[rows, cols],
    }
    if refl is not None:
        table["reflectance_2p2"] = c["refl"][rows, cols]
        table["bg_reflectance_2p2"] = c["mr"][rows, cols]
    if bt7_prev is not None and bt7_prev.shape == bt7.shape:
        table["bt_3p9_change_k"] = (bt7 - bt7_prev)[rows, cols]
    return mask, table


def write_outputs(tmp, out_id, mask, table, grid, lon, lat, when):
    """The mask COG and the fire-pixel GeoParquet; returns their filenames."""
    import geopandas
    import rasterio
    from shapely.geometry import Point

    mask_name, points_name = f"{out_id}-mask.tif", f"{out_id}-pixels.parquet"
    with rasterio.open(
        os.path.join(tmp, mask_name),
        "w",
        driver="COG",
        width=mask.shape[1],
        height=mask.shape[0],
        count=1,
        dtype="uint8",
        nodata=NODATA,
        crs=grid_crs(grid),
        transform=grid_transform(grid),
        compress="deflate",
        blocksize=512,
        overview_resampling="mode",
    ) as dst:
        dst.write(mask, 1)

    rows, cols = table["row"], table["col"]
    lons, lats = lon[rows, cols].astype("float64"), lat[rows, cols].astype("float64")
    frame = geopandas.GeoDataFrame(
        {
            **{k: v for k, v in table.items()},
            "longitude": lons,
            "latitude": lats,
            "scan_start": np.full(rows.size, np.datetime64(when.replace(tzinfo=None), "ms")),
        },
        geometry=[Point(x, y) for x, y in zip(lons, lats, strict=True)],
        crs="EPSG:4326",
    )
    frame.to_parquet(os.path.join(tmp, points_name), index=False, compression="zstd")
    return mask_name, points_name


# --------------------------------------------------------------------------- #
# the run: siblings and history by S3 key
# --------------------------------------------------------------------------- #


def scan_time(start):
    base = dt.datetime.strptime(start[:13], "%Y%j%H%M%S").replace(tzinfo=dt.UTC)
    return base + dt.timedelta(milliseconds=100 * int(start[13]))


def list_keys(s3, bucket, prefix):
    keys = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        keys += [o["Key"] for o in page.get("Contents", []) if o["Key"].endswith(".nc")]
    return keys


def find_scan(s3, bucket, root, m, start):
    """{band: key} for the bands of scan `start` that are in canonical storage."""
    found = {}
    for band in BANDS:
        stem = f"OR_ABI-L1b-Rad{m['scene']}-M{m['mode']}{band}_{m['sat']}_s{start}"
        keys = list_keys(s3, bucket, f"{root}{stem}")
        if keys:
            found[band] = sorted(keys)[-1]
    return found


def previous_c07(s3, bucket, root, m, start):
    """The latest C07 file whose scan started before `start` (within 2 hours)."""
    now = scan_time(start)
    best = None
    for back in (0, 1):
        hour = (now - dt.timedelta(hours=back)).strftime("%Y%j%H")
        stem = f"OR_ABI-L1b-Rad{m['scene']}-M{m['mode']}C07_{m['sat']}_s{hour}"
        for key in list_keys(s3, bucket, f"{root}{stem}"):
            token = NAME.search(key)["start"]
            if token < start and (best is None or token > best[0]):
                best = (token, key)
        if best:
            break
    return best


def read_object(s3, bucket, key, tmp, read, *args):
    """Download one object, read it with `read(path, *args)`, delete the copy."""
    path = os.path.join(tmp, "band.nc")
    s3.download_file(bucket, key, path)
    try:
        return read(path, *args)
    finally:
        os.remove(path)


def main():
    import boto3

    s3 = boto3.client("s3")
    out_bucket = os.environ["STAC_HIGHER_OUTPUT_BUCKET"]
    prefix = os.environ["STAC_HIGHER_OUTPUT_PREFIX"]
    manifest = json.loads(
        s3.get_object(Bucket=out_bucket, Key=os.environ["STAC_HIGHER_INPUT_MANIFEST"])[
            "Body"
        ].read()
    )
    print(f"batch {manifest['batch_id']}: {len(manifest['items'])} item(s)")

    scans = {}
    for entry in manifest["items"]:
        item = entry["item"]
        asset = next(iter(entry["assets"].values()))
        m = NAME.search(asset["key"].rsplit("/", 1)[-1]) or NAME.search(item["id"])
        if not m:
            print(f"  skip {item['id']}: not an ABI L1b name")
            continue
        if asset.get("staged"):
            raise SystemExit("source collection is not copy-mode: siblings are not readable")
        # canonical key is assets/{collection}/{item_id}/{filename}
        root = asset["key"].split(item["id"], 1)[0]
        scans.setdefault(
            (m["scene"], m["mode"], m["sat"], m["start"]), (m, asset["bucket"], root, item)
        )

    for (scene, _mode, sat, start), (m, bucket, root, source_item) in sorted(scans.items()):
        found = find_scan(s3, bucket, root, m, start)
        missing = [b for b in BANDS if b not in found]
        if missing:
            print(f"  scan {start}: waiting for {missing} (have {sorted(found)})")
            continue
        when = scan_time(start)
        out_id = f"{sat}_ABI_Rad{scene}_s{start}_fire"
        with tempfile.TemporaryDirectory() as tmp:
            bt7, grid = read_object(s3, bucket, found["C07"], tmp, read_l1b)
            bt14, _ = read_object(s3, bucket, found["C14"], tmp, read_l1b)
            bt15, _ = read_object(s3, bucket, found["C15"], tmp, read_l1b)
            refl = read_object(s3, bucket, found[REFLECTIVE_BAND], tmp, read_reflectance, bt7.shape)
            prev = previous_c07(s3, bucket, root, m, start)
            bt7_prev = read_object(s3, bucket, prev[1], tmp, read_l1b)[0] if prev else None
            lon, lat = lonlat(grid)
            sza = solar_zenith(lon, lat, when)
            glint = glint_angle(lon, lat, when, grid)
            mask, table = detect(
                bt7, bt14, bt15, sza, bt7_prev, refl=refl, glint=glint,
                known_heat=known_heat_mask(grid),
            )  # fmt: skip
            rows, cols = table["row"], table["col"]
            table["frp_mw"] = fire_radiative_power(
                table["bt_3p9_k"],
                table["bg_bt_3p9_k"],
                pixel_area_m2(grid, lon, lat)[rows, cols],
                grid,
            )
            mask_name, points_name = write_outputs(tmp, out_id, mask, table, grid, lon, lat, when)
            for name in (mask_name, points_name):
                s3.upload_file(os.path.join(tmp, name), out_bucket, f"{prefix}{name}")

        collection = source_item["collection"]
        item = {
            "type": "Feature",
            "stac_version": "1.0.0",
            "id": out_id,
            "collection": OUTPUT_COLLECTION,
            "geometry": source_item["geometry"],
            "bbox": source_item.get("bbox"),
            "properties": {
                "datetime": when.isoformat().replace("+00:00", "Z"),
                "platform": source_item["properties"].get("platform"),
                "instruments": ["abi"],
                "processing:level": "L2",
                "fire:pixel_count": int((~table["persistent_hotspot"]).sum()),
                "fire:high_confidence_count": int(
                    ((table["confidence"] == "high") & ~table["persistent_hotspot"]).sum()
                ),
                "fire:known_heat_count": int(table["persistent_hotspot"].sum()),
                "fire:frp_total_mw": round(
                    float(np.nansum(table["frp_mw"][~table["persistent_hotspot"]])), 1
                ),
                "fire:previous_scan": prev[0] if prev else None,
                "fire:algorithm": "demo-contextual-0.2",
            },
            "assets": {
                "mask": {
                    "href": mask_name,
                    "type": "image/tiff; application=geotiff; profile=cloud-optimized",
                    "roles": ["data"],
                    "title": "Fire mask (0 none, 1 low, 2 nominal, 3 high, 4 known non-fire heat"
                    " source, 100 cloud)",
                },
                "pixels": {
                    "href": points_name,
                    "type": "application/vnd.apache.parquet",
                    "roles": ["data"],
                    "title": "Fire pixels (GeoParquet)",
                },
            },
            # many-in/one-out across runs: cite the real sources, not the batch
            "links": [
                {
                    "rel": "derived_from",
                    "href": f"/collections/{collection}/items/{key.split('/')[-2]}",
                    "type": "application/geo+json",
                }
                for key in found.values()
            ],
        }
        if item["bbox"] is None:
            del item["bbox"]
        s3.put_object(
            Bucket=out_bucket, Key=f"{prefix}{out_id}.json", Body=json.dumps(item).encode()
        )
        print(
            f"  -> {out_id}: {table['row'].size} fire pixel(s), previous scan "
            f"{prev[0] if prev else 'none'}"
        )


if __name__ == "__main__":
    main()
