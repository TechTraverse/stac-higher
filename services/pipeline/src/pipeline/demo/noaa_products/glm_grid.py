"""noaa-glm-grid — gridded lightning from GOES GLM L2 LCFA.

One 20-second LCFA file in, one item out with:

* a 3-band float32 COG on the ABI 2 km full-disk fixed grid —
  band 1 flash extent density (flashes whose events touch the cell),
  band 2 total optical energy (fJ), band 3 minimum flash area (km^2);
* a GeoParquet table of the file's flashes (points).

NOAA publishes no gridded GLM on NODD. This is a simplified take on what
glmtools does: each GLM event (a ~8 km pixel) is stamped as a 4 x 4 block of
2 km cells instead of intersecting the real event polygon, and no parallax
re-navigation is applied. Fits the platform's one-file-in shape exactly.

Runs as `inline_python` on the `stactools` platform image.
"""

import datetime as dt
import json
import os
import re
import tempfile

import numpy as np

OUTPUT_COLLECTION = "__OUTPUT_COLLECTION__"
#: "file" = one item per 20-second LCFA file; "5min" = one per 5-minute window.
MODE = "__MODE__"
NAME = re.compile(r"OR_GLM-L2-LCFA_(?P<sat>G\d\d)_s(?P<start>\d{14})")

#: The ABI 2 km FULL-DISK fixed grid: pixel-centre scan angles. (CONUS would
#: miss most lightning outside the northern summer.)
H = 35786023.0
A, B = 6378137.0, 6356752.31414
SCALE = 5.6e-05
GRIDS = {
    # sat: (lon_0, x0 (west centre), y0 (north centre), cols, rows)
    "G19": (-75.0, -0.151844, 0.151844, 5424, 5424),
    "G16": (-75.0, -0.151844, 0.151844, 5424, 5424),
    "G18": (-137.0, -0.151844, 0.151844, 5424, 5424),
}
STAMP = 4  # an ~8 km GLM event covers 4 x 4 cells of the 2 km grid


def crs(sat):
    return f"+proj=geos +h={H} +lon_0={GRIDS[sat][0]} +sweep=x +a={A} +b={B} +units=m +no_defs"


def transform(sat):
    from rasterio.transform import Affine

    _, x0, y0, _, _ = GRIDS[sat]
    d = SCALE * H
    return Affine(d, 0.0, x0 * H - d / 2, 0.0, -d, y0 * H + d / 2)


def read_lcfa(path):
    import netCDF4

    out = {}
    with netCDF4.Dataset(path) as nc:
        for name in (
            "event_lat",
            "event_lon",
            "event_energy",
            "event_parent_group_id",
            "group_id",
            "group_parent_flash_id",
            "flash_id",
            "flash_lat",
            "flash_lon",
            "flash_energy",
            "flash_area",
            "flash_quality_flag",
            "flash_time_offset_of_first_event",
            "flash_time_offset_of_last_event",
        ):
            out[name] = np.ma.filled(nc[name][:], np.nan) if nc[name].size else np.array([])
        out["time_coverage_start"] = nc.time_coverage_start
    return out


def grid(lcfa, sat):
    """(fed, toe, mfa) float32 arrays on the full-disk fixed grid."""
    import pyproj

    _, x0, y0, cols, rows = GRIDS[sat]
    fed = np.zeros((rows, cols), "float32")
    toe = np.zeros((rows, cols), "float32")
    mfa = np.full((rows, cols), np.nan, "float32")
    if lcfa["event_lat"].size == 0:
        return fed, toe, mfa

    x, y = pyproj.Proj(crs(sat))(
        lcfa["event_lon"].astype("float64"), lcfa["event_lat"].astype("float64")
    )
    col = np.round((x / H - x0) / SCALE).astype("int64")
    row = np.round((y0 - y / H) / SCALE).astype("int64")
    ok = np.isfinite(x) & np.isfinite(y)

    # event -> group -> flash
    order = np.argsort(lcfa["group_id"])
    pos = np.searchsorted(lcfa["group_id"][order], lcfa["event_parent_group_id"])
    pos = np.clip(pos, 0, order.size - 1)
    flash_of_event = lcfa["group_parent_flash_id"][order][pos].astype("int64")
    forder = np.argsort(lcfa["flash_id"])
    fpos = np.clip(np.searchsorted(lcfa["flash_id"][forder], flash_of_event), 0, forder.size - 1)
    area_of_event = lcfa["flash_area"][forder][fpos].astype("float64") / 1e6  # m^2 -> km^2
    energy = lcfa["event_energy"].astype("float64") * 1e15  # J -> fJ

    offs = np.arange(STAMP) - STAMP // 2
    cells, flashes, areas = [], [], []
    for dr in offs:
        for dc in offs:
            r, c = row + dr, col + dc
            inside = ok & (r >= 0) & (r < rows) & (c >= 0) & (c < cols)
            np.add.at(toe, (r[inside], c[inside]), (energy[inside] / STAMP**2).astype("float32"))
            cells.append(r[inside] * cols + c[inside])
            flashes.append(flash_of_event[inside])
            areas.append(area_of_event[inside])
    cell, flash, area = np.concatenate(cells), np.concatenate(flashes), np.concatenate(areas)
    # one count per (flash, cell): a flash lights a cell once however many
    # of its events fall there
    _, first = np.unique(np.stack([flash, cell]), axis=1, return_index=True)
    cell, area = cell[first], area[first].astype("float32")
    np.add.at(fed.reshape(-1), cell, 1.0)
    flat = np.full(rows * cols, np.inf, "float32")
    np.minimum.at(flat, cell, area)
    mfa = np.where(np.isfinite(flat), flat, np.nan).reshape(rows, cols)
    return fed, toe, mfa


def scan_time(start):
    base = dt.datetime.strptime(start[:13], "%Y%j%H%M%S").replace(tzinfo=dt.UTC)
    return base + dt.timedelta(milliseconds=100 * int(start[13]))


def write_outputs(tmp, out_id, lcfa, sat, when):
    import geopandas
    import rasterio
    from shapely.geometry import Point

    fed, toe, mfa = grid(lcfa, sat)
    grid_name, flashes_name = f"{out_id}-grid.tif", f"{out_id}-flashes.parquet"
    with rasterio.open(
        os.path.join(tmp, grid_name),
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

    n = lcfa["flash_id"].size
    base = np.datetime64(when.replace(tzinfo=None), "ms")

    def stamp(name):
        return base + (np.asarray(lcfa[name], "float64") * 1000).astype("timedelta64[ms]")

    lons = np.asarray(lcfa["flash_lon"], "float64")
    lats = np.asarray(lcfa["flash_lat"], "float64")
    frame = geopandas.GeoDataFrame(
        {
            "flash_id": np.asarray(lcfa["flash_id"]).astype("int64"),
            "time_first_event": stamp("flash_time_offset_of_first_event") if n else [],
            "time_last_event": stamp("flash_time_offset_of_last_event") if n else [],
            "energy_j": np.asarray(lcfa["flash_energy"], "float64"),
            "area_km2": np.asarray(lcfa["flash_area"], "float64") / 1e6,
            "quality_flag": np.asarray(lcfa["flash_quality_flag"]).astype("int16"),
            "longitude": lons,
            "latitude": lats,
        },
        geometry=[Point(x, y) for x, y in zip(lons, lats, strict=True)],
        crs="EPSG:4326",
    )
    frame.to_parquet(os.path.join(tmp, flashes_name), index=False, compression="zstd")
    stats = {"flashes": int(n), "cells": int((fed > 0).sum()), "max_fed": float(fed.max())}
    return grid_name, flashes_name, stats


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
                "datetime": when.isoformat().replace("+00:00", "Z"),
                "start_datetime": when.isoformat().replace("+00:00", "Z"),
                "end_datetime": (when + dt.timedelta(seconds=20))
                .isoformat()
                .replace("+00:00", "Z"),
                "platform": source["properties"].get("platform"),
                "instruments": ["glm"],
                "glm:flash_count": stats["flashes"],
                "glm:lit_cells": stats["cells"],
                "glm:algorithm": "demo-grid-0.1",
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
# noaa-glm-5min — 5-minute gridded lightning (fan-in by S3 key).
#
# Deployed from this same file with MODE = "5min" (a revision's code is one
# string, so the two processes share read_lcfa() / grid() above).
#
# The source collection must be COPY mode. A run is triggered by every LCFA
# item; it acts only on the LAST 20-second file of a 5-minute window, lists the
# source collection's canonical prefix for that window's files and grids them
# together. One item per window: a 3-band COG (FED, TOE, MFA).
# --------------------------------------------------------------------------- #

WINDOW_FILES = 15
MIN_FILES = 13


def _iso(t):
    return t.isoformat().replace("+00:00", "Z")


def window_of(when):
    start = when.replace(minute=when.minute - when.minute % 5, second=0, microsecond=0)
    return start, start + dt.timedelta(minutes=5)


def merge(parts):
    """Concatenate LCFA files, keeping ids unique across files."""
    out = {k: [] for k in parts[0] if k != "time_coverage_start"}
    for n, p in enumerate(parts):
        if p["event_lat"].size == 0:
            continue
        off = n * (1 << 40)
        for k in out:
            v = np.asarray(p[k])
            if k in ("event_parent_group_id", "group_id", "group_parent_flash_id", "flash_id"):
                v = v.astype("int64") + off
            out[k].append(v)
    return {k: (np.concatenate(v) if v else np.array([])) for k, v in out.items()}


def accum_main():
    import boto3
    import rasterio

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
        if not m or asset.get("staged"):
            continue  # reference-mode items cannot be listed as siblings
        when = scan_time(m["start"])
        begin, end = window_of(when)
        if when + dt.timedelta(seconds=20) < end:
            continue  # not the window's last file
        root = asset["key"].split(source["id"], 1)[0]
        windows[(m["sat"], begin)] = (asset["bucket"], root, source)

    for (sat, begin), (bucket, root, source) in sorted(windows.items()):
        end = begin + dt.timedelta(minutes=5)
        stem = f"{root}OR_GLM-L2-LCFA_{sat}_s"
        keys = []
        for minute in range(5):
            token = (begin + dt.timedelta(minutes=minute)).strftime("%Y%j%H%M")
            pages = s3.get_paginator("list_objects_v2").paginate(
                Bucket=bucket, Prefix=f"{stem}{token}"
            )
            keys += [
                o["Key"] for p in pages for o in p.get("Contents", []) if o["Key"].endswith(".nc")
            ]
        if len(keys) < MIN_FILES:
            print(f"  window {begin:%H:%M}: only {len(keys)}/{WINDOW_FILES} files, skipping")
            continue
        out_id = f"{sat}_GLM_{begin:%Y%m%dT%H%M}_5min"
        name = f"{out_id}.tif"
        with tempfile.TemporaryDirectory() as tmp:
            parts = []
            for n, key in enumerate(sorted(keys)):
                path = os.path.join(tmp, f"{n}.nc")
                s3.download_file(bucket, key, path)
                parts.append(read_lcfa(path))
                os.remove(path)
            fed, toe, mfa = grid(merge(parts), sat)
            out = os.path.join(tmp, name)
            with rasterio.open(
                out,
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
                "glm:lit_cells": int((fed > 0).sum()),
                "glm:max_flash_extent_density": float(fed.max()),
                "glm:algorithm": "demo-grid-0.1",
            },
            "assets": {
                "grid": {
                    "href": name,
                    "type": "image/tiff; application=geotiff; profile=cloud-optimized",
                    "roles": ["data"],
                    "title": "5-minute flash extent density, optical energy, minimum flash area",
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
            f" max FED {fed.max():.0f}"
        )


if __name__ == "__main__":
    (accum_main if MODE == "5min" else main)()
