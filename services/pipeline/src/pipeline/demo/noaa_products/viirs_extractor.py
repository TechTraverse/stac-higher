"""noaa-viirs-efire-metadata — extractor for NOAA VIIRS I-band
active-fire EDR granules (EFIRE-VIIRSI). Dates the granule from
`time_coverage_start/end` and footprints it from the file's own
`geospatial_bounds` polygon (falling back to its bounding box when the swath
polygon is not valid, e.g. over a pole). Needs the `stactools` image."""

import json
import os
import tempfile


def main():
    import boto3
    import netCDF4
    from shapely import wkt
    from shapely.geometry import box, mapping

    s3 = boto3.client("s3")
    bucket = os.environ["STAC_HIGHER_OUTPUT_BUCKET"]
    prefix = os.environ["STAC_HIGHER_OUTPUT_PREFIX"]
    manifest = json.loads(
        s3.get_object(Bucket=bucket, Key=os.environ["STAC_HIGHER_INPUT_MANIFEST"])["Body"].read()
    )
    for entry in manifest["items"]:
        item = entry["item"]
        asset_key, asset = next(iter(entry["assets"].items()))
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "g.nc")
            s3.download_file(asset["bucket"], asset["key"], path)
            with netCDF4.Dataset(path) as nc:
                start, end = nc.time_coverage_start, nc.time_coverage_end
                bounds = wkt.loads(nc.geospatial_bounds)
                sat = str(getattr(nc, "satellite_name", "")).lower()
                nfire = len(nc.dimensions["nfire"])
        geom = bounds if bounds.is_valid and bounds.area < 3000 else box(*bounds.bounds)
        item["geometry"] = mapping(geom)
        item["bbox"] = list(geom.bounds)
        props = item["properties"]
        props.update(
            {
                "datetime": start,
                "start_datetime": start,
                "end_datetime": end,
                "instruments": ["viirs"],
                "fire:pixel_count": int(nfire),
            }
        )
        if sat:
            props["platform"] = sat
        item["assets"][asset_key]["type"] = "application/x-netcdf"
        item["assets"][asset_key].setdefault("roles", ["data"])
        s3.put_object(
            Bucket=bucket, Key=f"{prefix}{item['id']}.json", Body=json.dumps(item).encode()
        )
        print(f"  {item['id']}: {start} nfire={nfire}")


if __name__ == "__main__":
    main()
