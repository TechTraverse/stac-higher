"""noaa-glm-metadata — extractor for GOES GLM L2 LCFA files.

Dates each 20-second file from its `_sYYYYDDDHHMMSSt` token and footprints it
with the instrument's approximate field of view (a lat/lon box around the
sub-satellite point): an LCFA file is a list of flashes, not a raster, so
there is no grid to footprint from.
"""

import datetime as dt
import json
import os
import re

NAME = re.compile(r"OR_GLM-L2-LCFA_(?P<sat>G\d\d)_s(?P<start>\d{14})")
SUB_SATELLITE_LON = {"G16": -75.2, "G19": -75.2, "G17": -137.2, "G18": -137.2}


def main():
    import boto3

    s3 = boto3.client("s3")
    bucket = os.environ["STAC_HIGHER_OUTPUT_BUCKET"]
    prefix = os.environ["STAC_HIGHER_OUTPUT_PREFIX"]
    manifest = json.loads(
        s3.get_object(Bucket=bucket, Key=os.environ["STAC_HIGHER_INPUT_MANIFEST"])["Body"].read()
    )
    for entry in manifest["items"]:
        item = entry["item"]
        asset_key, asset = next(iter(entry["assets"].items()))
        name = (asset.get("href") or "").split("?", 1)[0].rsplit("/", 1)[-1] or item["id"]
        m = NAME.search(name) or NAME.search(item["id"])
        if not m:
            raise SystemExit(f"not a GLM LCFA name: {name!r}")
        d = m["start"]
        when = dt.datetime.strptime(d[:13], "%Y%j%H%M%S").replace(tzinfo=dt.UTC) + dt.timedelta(
            milliseconds=100 * int(d[13])
        )
        lon = SUB_SATELLITE_LON.get(m["sat"], -75.2)
        west, east, south, north = lon - 66.0, lon + 66.0, -54.0, 54.0
        if west < -180.0:  # keep GOES-West clear of the antimeridian
            west = -180.0
        item["geometry"] = {
            "type": "Polygon",
            "coordinates": [
                [[west, south], [east, south], [east, north], [west, north], [west, south]]
            ],
        }
        item["bbox"] = [west, south, east, north]
        props = item["properties"]
        props["datetime"] = when.isoformat().replace("+00:00", "Z")
        props["platform"] = f"goes-{m['sat'][1:]}"
        props["instruments"] = ["glm"]
        item["assets"][asset_key]["type"] = "application/x-netcdf"
        item["assets"][asset_key].setdefault("roles", ["data"])
        s3.put_object(
            Bucket=bucket, Key=f"{prefix}{item['id']}.json", Body=json.dumps(item).encode()
        )
        print(f"  {item['id']}: {props['datetime']}")


if __name__ == "__main__":
    main()
