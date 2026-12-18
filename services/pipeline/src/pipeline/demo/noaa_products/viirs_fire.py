"""noaa-viirs-fire-points — NOAA's VIIRS 375 m active-fire EDR
(EFIRE-VIIRSI, NetCDF) republished as analysis-ready GeoParquet.

One granule in; one item out with a GeoParquet table of its fire pixels
(every `FP_*` variable as a column). Granules with no fire write nothing.
This is a repackaging of NOAA's validated product, not a new detection.
"""

import json
import os
import tempfile

import numpy as np

OUTPUT_COLLECTION = "__OUTPUT_COLLECTION__"


def main():
    import boto3
    import geopandas
    import netCDF4
    from shapely.geometry import MultiPoint, Point, mapping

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
        out_id = f"{source['id']}_points"
        name = f"{out_id}.parquet"
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "g.nc")
            s3.download_file(asset["bucket"], asset["key"], path)
            with netCDF4.Dataset(path) as nc:
                n = len(nc.dimensions["nfire"])
                if n == 0:
                    print(f"  {source['id']}: no fire pixels")
                    continue
                cols = {
                    v[3:].lower(): np.ma.filled(nc[v][:], np.nan if nc[v].dtype.kind == "f" else -1)
                    for v in nc.variables
                    if v.startswith("FP_")
                }
            lons, lats = cols["longitude"].astype("float64"), cols["latitude"].astype("float64")
            cols["granule_start"] = np.full(
                n, np.datetime64(source["properties"]["datetime"][:19], "s")
            )
            cols["platform"] = np.full(n, source["properties"].get("platform", ""))
            frame = geopandas.GeoDataFrame(
                cols,
                geometry=[Point(x, y) for x, y in zip(lons, lats, strict=True)],
                crs="EPSG:4326",
            )
            out = os.path.join(tmp, name)
            frame.to_parquet(out, index=False, compression="zstd")
            s3.upload_file(out, bucket, f"{prefix}{name}")
        hull = MultiPoint(list(zip(lons, lats, strict=True))).convex_hull.buffer(0.01)
        props = {
            k: v
            for k, v in source["properties"].items()
            if k in ("datetime", "start_datetime", "end_datetime", "platform", "instruments")
        }
        props.update(
            {
                "fire:pixel_count": int(n),
                "fire:total_frp_mw": float(np.nansum(cols["fireradiativepower"])),
                "processing:level": "L2",
            }
        )
        item = {
            "type": "Feature",
            "stac_version": "1.0.0",
            "id": out_id,
            "collection": OUTPUT_COLLECTION,
            "geometry": mapping(hull),
            "bbox": list(hull.bounds),
            "properties": props,
            "assets": {
                "pixels": {
                    "href": name,
                    "type": "application/vnd.apache.parquet",
                    "roles": ["data"],
                    "title": "Fire pixels (GeoParquet)",
                }
            },
            "links": [],
        }
        s3.put_object(Bucket=bucket, Key=f"{prefix}{out_id}.json", Body=json.dumps(item).encode())
        print(f"  -> {out_id}: {n} fire pixel(s)")


if __name__ == "__main__":
    main()
