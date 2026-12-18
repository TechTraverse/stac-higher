"""noaa-goes-fire — active-fire detections from GOES ABI **L1b**.

What it proves (the "sibling and history" pattern, current functionality only):

* The source collection ingests three L1b band files per scan (C07 3.9 um,
  C14 11.2 um, C15 12.3 um) in COPY mode, one item per file.
* A run is triggered by ANY of those items. It lists its source collection's
  canonical prefix (`assets/{collection}/`), which the run credentials allow,
  to find the SIBLING bands of the same scan by the `_sYYYYDDDHHMMSSt` token.
  An incomplete scan writes nothing; the last band to land completes it.
* The same listing finds the PREVIOUS scan's C07 file, for a 5-minute
  temporal difference.

The detection itself is deliberately simple (a contextual 3.9/11.2 um test,
after the shape of the NOAA FDC algorithm, without its ancillary inputs):
it is here to exercise the platform, and to be scored against NOAA's own
ABI-L2-FDCC. Outputs, per scan: a categorical fire-mask COG in the native
fixed-grid projection, and a GeoParquet table of fire pixels.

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
BANDS = ("C07", "C14", "C15")
NAME = re.compile(
    r"OR_ABI-L1b-Rad(?P<scene>C|F|M\d)-M(?P<mode>\d)(?P<band>C\d\d)_(?P<sat>G\d\d)_s(?P<start>\d{14})"
)

# mask classes
NO_FIRE, FIRE_LOW, FIRE_NOMINAL, FIRE_HIGH, CLOUD, NODATA = 0, 1, 2, 3, 100, 255
WINDOW_RADIUS = 7  # 15 x 15 pixels = 30 km at nadir
CLOUD_BT14_K = 265.0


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
        }
    return bt.astype("float32"), grid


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


def detect(bt7, bt14, bt15, sza, bt7_prev=None):
    """Fire mask (uint8) and a dict of per-fire-pixel columns."""
    valid = np.isfinite(bt7) & np.isfinite(bt14) & np.isfinite(sza)
    day = sza < 85.0
    with np.errstate(invalid="ignore"):
        d = bt7 - bt14
        split = bt14 - bt15 if bt15 is not None else np.zeros_like(bt14)
        cloud = valid & (
            (bt14 < CLOUD_BT14_K) | (day & (bt14 < 285.0) & (d > 20.0) & (bt7 < 310.0))
        )
        # potential fire pixels: left out of every background
        potential = (
            valid & ~cloud & np.where(day, (bt7 > 290.0) & (d > 8.0), (bt7 > 285.0) & (d > 4.0))
        )
    bg_ok = valid & ~cloud & ~potential
    # cloud edges are the main source of 3.9 um false alarms without a visible band
    near_cloud = _box(cloud, 2) > 0
    m7, s7 = background(bt7, bg_ok)
    md, sd = background(d, bg_ok)
    with np.errstate(invalid="ignore"):
        k7 = bt7 - m7
        kd = d - md
        contextual = (
            potential
            & (k7 > np.maximum(3.5 * s7, np.where(day, 8.0, 4.0)))
            & (kd > np.maximum(3.5 * sd, np.where(day, 8.0, 4.0)))
            & ~near_cloud
        )
        absolute = valid & ~cloud & np.where(day, bt7 > 335.0, bt7 > 315.0) & (d > 15.0)
        fire = contextual | absolute
        high = fire & (absolute | (kd > 25.0))
        low = fire & ~high & day & (kd < 10.0)
    mask = np.full(bt7.shape, NO_FIRE, dtype="uint8")
    mask[~valid] = NODATA
    mask[cloud] = CLOUD
    mask[fire] = FIRE_NOMINAL
    mask[low] = FIRE_LOW
    mask[high] = FIRE_HIGH

    rows, cols = np.nonzero(fire)
    table = {
        "row": rows.astype("int32"),
        "col": cols.astype("int32"),
        "confidence": np.array(["low", "nominal", "high"])[mask[rows, cols].astype("int8") - 1],
        "bt_3p9_k": bt7[rows, cols],
        "bt_11p2_k": bt14[rows, cols],
        "bt_diff_k": d[rows, cols],
        "bg_bt_3p9_k": m7[rows, cols],
        "bg_bt_diff_k": md[rows, cols],
        "split_window_k": split[rows, cols],
        "solar_zenith_deg": sza[rows, cols],
    }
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
            bts = {}
            for band, key in found.items():
                path = os.path.join(tmp, f"{band}.nc")
                s3.download_file(bucket, key, path)
                bts[band], grid = read_l1b(path)
                os.remove(path)
            prev = previous_c07(s3, bucket, root, m, start)
            bt7_prev = None
            if prev:
                path = os.path.join(tmp, "prev.nc")
                s3.download_file(bucket, prev[1], path)
                bt7_prev, _ = read_l1b(path)
                os.remove(path)
            lon, lat = lonlat(grid)
            sza = solar_zenith(lon, lat, when)
            mask, table = detect(bts["C07"], bts["C14"], bts["C15"], sza, bt7_prev)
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
                "fire:pixel_count": int(table["row"].size),
                "fire:high_confidence_count": int((table["confidence"] == "high").sum()),
                "fire:previous_scan": prev[0] if prev else None,
                "fire:algorithm": "demo-contextual-0.1",
            },
            "assets": {
                "mask": {
                    "href": mask_name,
                    "type": "image/tiff; application=geotiff; profile=cloud-optimized",
                    "roles": ["data"],
                    "title": "Fire mask (0 none, 1 low, 2 nominal, 3 high, 100 cloud)",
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
