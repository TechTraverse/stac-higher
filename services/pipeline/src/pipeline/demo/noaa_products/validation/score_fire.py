"""Score `fire.detect()` against NOAA's ABI-L2-FDCC (GitHub #354).

    cd services/pipeline
    uv run python -m pipeline.demo.noaa_products.validation.score_fire \
        --cache ~/.cache/stac-higher-fire --sample new-holdout

Offline tool, not part of CI and not platform code. For every scan of a
sample it downloads, over anonymous HTTPS from the public `noaa-goes19`
bucket, the L1b band files the process reads (this scan's C07/C14/C15 and
reflective band, the earlier scans' C07) and NOAA's FDC file with the same
scan-start token, runs the detection locally and compares the two masks
pixel by pixel on their shared 2 km fixed grid.

Reported per illumination regime of the PIXEL (solar zenith: day < 80,
terminator 80-95, night > 95 degrees):

* recall against NOAA's high-quality fire pixels (FDC mask codes 10, 11, 13
  and their temporally filtered twins 30, 31, 33): the share with one of our
  detections on the pixel or one of its 8 neighbours;
* recall against every NOAA fire pixel (codes 10-15 and 30-35);
* the share of our detections with NO NOAA fire pixel (any code) on the
  pixel or its 8 neighbours.

`--fire-module PATH` scores another copy of fire.py (for example the one from
before a change: `git show <rev>:<path>/fire.py > /tmp/fire_before.py`); the
arguments `detect()` does not name are simply not passed.

The cache directory must be outside the repository; a full run of both
samples downloads about 5 GB.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import importlib.util
import inspect
import json
import re
import sys
import urllib.request
from pathlib import Path

import numpy as np

BUCKET_URL = "https://noaa-goes19.s3.amazonaws.com/"
LISTED = re.compile(r"<Key>([^<]+)</Key>.*?<Size>(\d+)</Size>", re.S)
NEXT = re.compile(r"<NextContinuationToken>([^<]+)</NextContinuationToken>")
START = re.compile(r"_s(\d{14})_")

#: Scans scored per hour: the CONUS scans that start at these minutes.
MINUTES = (1, 21, 41)
#: name -> ((first hour UTC, hours), ...). Thresholds are chosen on `tune`
#: only. `old-holdout` was held out in round one of #354 and has been looked
#: at since, so it is no longer a true hold-out; `new-holdout` (one spring,
#: one autumn day, named on 2026-12-20 before any of it was scored) is what
#: the README reports.
SAMPLES = {
    "tune": (("2026-12-14T00", 24), ("2026-08-10T00", 24)),
    "old-holdout": (("2026-12-16T00", 24), ("2026-08-12T00", 24)),
    "new-holdout": (("2026-04-15T00", 24), ("2026-10-14T00", 24)),
}
#: The days fire.KNOWN_HEAT_SOURCES is built from: every day thresholds may
#: be chosen on, never the new hold-out.
SAMPLES["history"] = SAMPLES["tune"] + SAMPLES["old-holdout"]

HIGH_QUALITY = (10, 11, 13, 30, 31, 33)
ALL_FIRE = (10, 11, 12, 13, 14, 15, 30, 31, 32, 33, 34, 35)
REGIMES = ("day", "terminator", "night")
#: NOAA mask codes for a pixel its algorithm looked at and called fire-free.
#: Everything else that is not fire was never tested by NOAA (water, a
#: surface type it excludes, block-out zones) or was called cloud.
PROCESSED_NO_FIRE = 100
COUNTS = (
    "noaa_hq", "noaa_hq_found", "noaa_all", "noaa_all_found", "ours", "ours_unmatched",
    "ours_unmatched_far", "ours_unmatched_noaa_clear",
)  # fmt: skip


# --------------------------------------------------------------------------- #
# NODD: listing and download
# --------------------------------------------------------------------------- #


def list_hour(product: str, hour: dt.datetime, cache: Path) -> dict[str, int]:
    """{key: size} of one product-hour prefix (listings of past hours are cached)."""
    prefix = f"{product}/{hour:%Y/%j/%H}/"
    cached = cache / "listings" / (prefix.replace("/", "_") + ".json")
    if cached.exists():
        return json.loads(cached.read_text())
    keys: dict[str, int] = {}
    token = ""
    while True:
        url = f"{BUCKET_URL}?list-type=2&prefix={prefix}" + (
            f"&continuation-token={urllib.request.quote(token, safe='')}" if token else ""
        )
        with urllib.request.urlopen(url, timeout=60) as response:
            body = response.read().decode()
        for key, size in LISTED.findall(body):
            keys[key] = int(size)
        more = NEXT.search(body)
        token = more[1] if more else ""
        if not token:
            break
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_text(json.dumps(keys))
    return keys


def fetch(key: str, cache: Path) -> Path:
    path = cache / key
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(".part")
        with urllib.request.urlopen(BUCKET_URL + key, timeout=300) as response:
            partial.write_bytes(response.read())
        partial.rename(path)
    return path


def plan(sample: str, cache: Path, bands: tuple[str, ...], history: int) -> list[dict]:
    """One entry per scan: the keys (and sizes) of everything it needs."""
    scans = []
    for first, hours in SAMPLES[sample]:
        begin = dt.datetime.fromisoformat(first).replace(tzinfo=dt.UTC)
        for n in range(hours):
            hour = begin + dt.timedelta(hours=n)
            l1b = {
                **list_hour("ABI-L1b-RadC", hour - dt.timedelta(hours=1), cache),
                **list_hour("ABI-L1b-RadC", hour, cache),
            }
            fdc = list_hour("ABI-L2-FDCC", hour, cache)
            c07 = sorted((START.search(k)[1], k) for k in l1b if "C07_G19" in k)
            for minute in MINUTES:
                stem = f"{hour:%Y%j%H}{minute:02d}"
                at = [i for i, (token, _) in enumerate(c07) if token.startswith(stem)]
                if not at:
                    print(f"  no scan at {hour:%Y-%m-%d %H}:{minute:02d}", file=sys.stderr)
                    continue
                token = c07[at[0]][0]
                keys = {
                    band: next((k for k in l1b if f"{band}_G19_s{token}" in k), None)
                    for band in bands
                }
                keys["FDC"] = next((k for k in fdc if f"_s{token}" in k), None)
                if None in keys.values():
                    print(f"  scan {token}: incomplete on NODD, skipped", file=sys.stderr)
                    continue
                for back in range(1, history + 1):
                    if at[0] - back >= 0:
                        keys[f"C07-{back}"] = c07[at[0] - back][1]
                sizes = {**l1b, **fdc}
                scans.append(
                    {"start": token, "keys": keys, "bytes": {n: sizes[k] for n, k in keys.items()}}
                )
    return scans


# --------------------------------------------------------------------------- #
# scoring
# --------------------------------------------------------------------------- #


def load_fire(path: str | None):
    if path is None:
        from pipeline.demo.noaa_products import fire

        return fire
    spec = importlib.util.spec_from_file_location("fire_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_fdc_mask(path: Path) -> np.ndarray:
    import netCDF4

    with netCDF4.Dataset(path) as nc:
        nc.set_auto_maskandscale(False)
        return np.asarray(nc["Mask"][:])


def read_fdc_power(path: Path) -> np.ndarray:
    """NOAA's fire radiative power (MW), NaN where it reports none."""
    import netCDF4

    with netCDF4.Dataset(path) as nc:
        nc.set_auto_maskandscale(True)
        return np.ma.filled(nc["Power"][:].astype("float32"), np.nan)


def near(a: np.ndarray, reach: int = 1) -> np.ndarray:
    """True where `a` is true on the pixel or within `reach` pixels of it."""
    p = np.pad(a, reach)
    out = np.zeros_like(a)
    rows, cols = a.shape
    for dr in range(2 * reach + 1):
        for dc in range(2 * reach + 1):
            out |= p[dr : dr + rows, dc : dc + cols]
    return out


def regime_of(sza: np.ndarray) -> np.ndarray:
    """0 day, 1 terminator, 2 night; -1 where the sun angle is unknown."""
    out = np.full(sza.shape, -1, dtype="int8")
    with np.errstate(invalid="ignore"):
        out[sza < 80.0] = 0
        out[(sza >= 80.0) & (sza <= 95.0)] = 1
        out[sza > 95.0] = 2
    return out


def compare(ours: np.ndarray, fdc_mask: np.ndarray, sza: np.ndarray) -> dict:
    """Counts per regime for one scan; `ours` is a boolean fire mask."""
    hq, every = np.isin(fdc_mask, HIGH_QUALITY), np.isin(fdc_mask, ALL_FIRE)
    ours_near, noaa_near, noaa_wide = near(ours), near(every), near(every, 3)
    noaa_clear = fdc_mask == PROCESSED_NO_FIRE
    regime = regime_of(sza)
    out = {}
    for n, name in enumerate(REGIMES):
        here = regime == n
        out[name] = {
            "noaa_hq": int((hq & here).sum()),
            "noaa_hq_found": int((hq & here & ours_near).sum()),
            "noaa_all": int((every & here).sum()),
            "noaa_all_found": int((every & here & ours_near).sum()),
            "ours": int((ours & here).sum()),
            "ours_unmatched": int((ours & here & ~noaa_near).sum()),
            # diagnostics, not targets: how many of the unmatched are not even
            # within 3 pixels of a NOAA fire, and how many sit on a pixel
            # NOAA examined and called fire-free
            "ours_unmatched_far": int((ours & here & ~noaa_wide).sum()),
            "ours_unmatched_noaa_clear": int((ours & here & ~noaa_near & noaa_clear).sum()),
        }
    return out


def score_scan(
    scan: dict, cache: str, fire_module: str | None, dump: str | None, collect: bool = False
) -> dict:
    fire = load_fire(fire_module)
    cache_dir = Path(cache)
    paths = {name: cache_dir / key for name, key in scan["keys"].items()}
    bt7, grid = fire.read_l1b(paths["C07"])
    bt14, _ = fire.read_l1b(paths["C14"])
    bt15, _ = fire.read_l1b(paths["C15"])
    lon, lat = fire.lonlat(grid)
    sza = fire.solar_zenith(lon, lat, fire.scan_time(scan["start"]))
    available = {"bt7": bt7, "bt14": bt14, "bt15": bt15, "sza": sza}
    for back, name in ((1, "bt7_prev"), (2, "bt7_prev2")):
        if f"C07-{back}" in paths:
            available[name] = fire.read_l1b(paths[f"C07-{back}"])[0]
    reflective = getattr(fire, "REFLECTIVE_BAND", None)
    if reflective and reflective in paths:
        available["refl"] = fire.read_reflectance(paths[reflective], bt7.shape)
    wanted = inspect.signature(fire.detect).parameters
    if "glint" in wanted:
        available["glint"] = fire.glint_angle(lon, lat, fire.scan_time(scan["start"]), grid)
    if "known_heat" in wanted and not collect:
        available["known_heat"] = fire.known_heat_mask(grid)
    mask, table = fire.detect(**{k: v for k, v in available.items() if k in wanted})
    ours = np.zeros(mask.shape, dtype=bool)
    ours[table["row"], table["col"]] = True
    fdc_mask = read_fdc_mask(paths["FDC"])
    if fdc_mask.shape != ours.shape:
        raise SystemExit(f"scan {scan['start']}: FDC grid {fdc_mask.shape} != L1b {ours.shape}")
    result = {"start": scan["start"], "regimes": compare(ours, fdc_mask, sza)}
    if "persistent_hotspot" in table:
        kept = ours.copy()
        flagged = table["persistent_hotspot"]
        kept[table["row"][flagged], table["col"][flagged]] = False
        result["regimes_without_known_heat"] = compare(kept, fdc_mask, sza)
    if collect:
        matched = near(np.isin(fdc_mask, ALL_FIRE))[table["row"], table["col"]]
        result["detections"] = [
            [int(r), int(c), round(float(lon[r, c]), 4), round(float(lat[r, c]), 4), bool(m)]
            for r, c, m in zip(table["row"], table["col"], matched, strict=True)
        ]

    if hasattr(fire, "fire_radiative_power"):
        frp = fire.fire_radiative_power(
            bt7[table["row"], table["col"]],
            table["bg_bt_3p9_k"],
            fire.pixel_area_m2(grid)[table["row"], table["col"]],
            grid,
        )
        noaa = read_fdc_power(paths["FDC"])[table["row"], table["col"]]
        both = np.isfinite(frp) & (frp > 0) & np.isfinite(noaa) & (noaa > 0)
        result["frp"] = [[round(float(a), 2), round(float(b), 2)]
                         for a, b in zip(frp[both], noaa[both], strict=True)]  # fmt: skip
    if dump:
        every = near(np.isin(fdc_mask, ALL_FIRE))
        Path(dump).mkdir(parents=True, exist_ok=True)
        np.savez_compressed(
            Path(dump) / f"{scan['start']}.npz",
            matched=every[table["row"], table["col"]],
            **table,
        )
    return result


def totals(results: list[dict], key: str = "regimes") -> dict:
    out = {name: dict.fromkeys(COUNTS, 0) for name in (*REGIMES, "all")}
    for result in results:
        for name in REGIMES:
            for count in COUNTS:
                out[name][count] += result[key][name][count]
                out["all"][count] += result[key][name][count]
    return out


def share(part: int, whole: int) -> str:
    return f"{part:>6}/{whole:<6} {100.0 * part / whole:5.1f}%" if whole else f"{'-':>20}"


def report(results: list[dict]) -> str:
    text = table_text(results, "regimes")
    if all("regimes_without_known_heat" in result for result in results):
        text += "\n\nwithout detections at known non-fire heat sources (fire.KNOWN_HEAT_SOURCES):\n"
        text += table_text(results, "regimes_without_known_heat")
    pairs = np.array([p for r in results for p in r.get("frp", [])], dtype="float64")
    if pairs.size:
        ratio = pairs[:, 0] / pairs[:, 1]
        text += (
            f"\nFRP on {len(pairs)} pixels both report: median ours/NOAA {np.median(ratio):.2f}"
            f" (quartiles {np.percentile(ratio, 25):.2f}-{np.percentile(ratio, 75):.2f}),"
            f" log-log correlation {np.corrcoef(*np.log(pairs).T)[0, 1]:.2f}"
        )
    return text


def table_text(results: list[dict], key: str) -> str:
    lines = [
        f"{'':<11}{'recall, NOAA high-quality':>22}{'recall, all NOAA fire':>24}"
        f"{'ours with no NOAA fire':>24}{'... none within 3 px':>22}{'... NOAA says clear':>21}"
    ]
    for name, row in totals(results, key).items():
        lines.append(
            f"{name:<11}{share(row['noaa_hq_found'], row['noaa_hq']):>22}"
            f"{share(row['noaa_all_found'], row['noaa_all']):>24}"
            f"{share(row['ours_unmatched'], row['ours']):>24}"
            f"{share(row['ours_unmatched_far'], row['ours']):>22}"
            f"{share(row['ours_unmatched_noaa_clear'], row['ours']):>21}"
        )
    return "\n".join(lines)


#: A pixel goes into fire.KNOWN_HEAT_SOURCES when the detection fired there in
#: at least this many of the sample's scans, on at least this many days, and
#: NOAA reported no fire of any code within one pixel in ANY of those scans.
KNOWN_HEAT_MIN_SCANS = 6
KNOWN_HEAT_MIN_DAYS = 2


def known_heat_sources(results: list[dict]) -> list[tuple[float, float]]:
    """(lon, lat) of the pixels that meet the KNOWN_HEAT_* criteria."""
    seen: dict[tuple[int, int], dict] = {}
    for result in results:
        day = result["start"][:7]
        for row, col, lon, lat, matched in result["detections"]:
            entry = seen.setdefault((row, col), {"scans": 0, "days": set(), "matched": False})
            entry["scans"] += 1
            entry["days"].add(day)
            entry["matched"] |= matched
            entry["at"] = (lon, lat)
    return sorted(
        entry["at"]
        for entry in seen.values()
        if entry["scans"] >= KNOWN_HEAT_MIN_SCANS
        and len(entry["days"]) >= KNOWN_HEAT_MIN_DAYS
        and not entry["matched"]
    )


def write_known_heat(path: Path, sources: list, header: str) -> None:
    """Replace the generated block between the BEGIN/END markers of fire.py."""
    text = path.read_text()
    begin, end = "# BEGIN KNOWN_HEAT_SOURCES\n", "# END KNOWN_HEAT_SOURCES"
    if text.count(begin) != 1 or text.count(end) != 1:
        raise SystemExit(f"{path}: no single KNOWN_HEAT_SOURCES block")
    import textwrap

    rows = "".join(f"    ({lon:.4f}, {lat:.4f}),\n" for lon, lat in sources)
    comment = "".join(f"# {line}\n" for line in textwrap.wrap(header, 76))
    block = f"{comment}KNOWN_HEAT_SOURCES = (\n{rows})  # fmt: skip\n"
    head, rest = text.split(begin)
    path.write_text(head + begin + block + end + rest.split(end, 1)[1])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--cache", required=True, help="download directory, outside the repo")
    parser.add_argument("--sample", choices=sorted(SAMPLES), default="new-holdout")
    parser.add_argument("--fire-module", help="score this copy of fire.py instead")
    parser.add_argument("--extra-bands", default="", help="comma list, downloaded but not scored")
    parser.add_argument("--only", help="regex on the scan-start token, e.g. '^2026222(1[5-9]|2)'")
    parser.add_argument("--plan-only", action="store_true", help="list the scans and sizes")
    parser.add_argument("--json", help="write per-scan counts here")
    parser.add_argument("--dump", help="write per-detection tables (.npz) here")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument(
        "--build-known-heat",
        action="store_true",
        help="rebuild fire.KNOWN_HEAT_SOURCES from this sample (never from a hold-out)",
    )
    args = parser.parse_args(argv)
    if args.build_known_heat and args.sample == "new-holdout":
        raise SystemExit("build the known-heat table from tuning days, never the hold-out")

    cache = Path(args.cache).expanduser().resolve()
    repo = Path(__file__).resolve().parents[7]
    if cache.is_relative_to(repo):
        raise SystemExit(f"--cache must be outside the repository ({repo})")
    fire = load_fire(args.fire_module)
    reflective = getattr(fire, "REFLECTIVE_BAND", None)
    history = 2 if "bt7_prev2" in inspect.signature(fire.detect).parameters else 1
    bands = tuple(
        dict.fromkeys(
            ("C07", "C14", "C15", *([reflective] if reflective else []),
             *filter(None, args.extra_bands.split(",")))
        )
    )  # fmt: skip
    scans = plan(args.sample, cache, bands, history)
    if args.only:
        scans = [scan for scan in scans if re.search(args.only, scan["start"])]
    size = sum(sum(scan["bytes"].values()) for scan in scans)
    print(f"sample {args.sample}: {len(scans)} scans, bands {bands}, {size / 1e9:.2f} GB")
    for first, hours in SAMPLES[args.sample]:
        print(f"  {hours} h from {first}Z, scans starting at minutes {MINUTES} of each hour")
    if args.plan_only:
        for scan in scans:
            print(f"  {scan['start']}  {sum(scan['bytes'].values()) / 1e6:6.1f} MB")
        return 0

    keys = sorted({key for scan in scans for key in scan["keys"].values()})
    with concurrent.futures.ThreadPoolExecutor(16) as pool:
        list(pool.map(lambda key: fetch(key, cache), keys))
    with concurrent.futures.ProcessPoolExecutor(args.workers) as pool:
        results = list(
            pool.map(
                score_scan,
                scans,
                [str(cache)] * len(scans),
                [args.fire_module] * len(scans),
                [args.dump] * len(scans),
                [args.build_known_heat] * len(scans),
            )
        )
    if args.json:
        Path(args.json).write_text(json.dumps({"sample": args.sample, "scans": results}))
    if args.build_known_heat:
        sources = known_heat_sources(results)
        module = Path(args.fire_module or load_fire(None).__file__)
        days = sorted({result["start"][:7] for result in results})
        write_known_heat(
            module,
            sources,
            f"{len(sources)} pixels from --sample {args.sample} (scan days {', '.join(days)}):"
            f" >= {KNOWN_HEAT_MIN_SCANS} scans on >= {KNOWN_HEAT_MIN_DAYS} days, never NOAA fire."
            f" Rebuild: python -m pipeline.demo.noaa_products.validation.score_fire"
            f" --sample {args.sample} --cache DIR --build-known-heat",
        )
        print(f"wrote {len(sources)} known heat sources to {module}")
        return 0
    print(report(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
