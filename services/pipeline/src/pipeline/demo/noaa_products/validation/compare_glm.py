"""Offline check of `glm_grid.py` against glmtools. Not part of CI; needs the
network once (`fetch`) and nothing from the platform.

    cd services/pipeline
    V() { uv run python -m pipeline.demo.noaa_products.validation.compare_glm "$@"; }
    C=~/glm-validation                      # any directory OUTSIDE the repo

    V fetch     --cache $C --hour 2026-351-20
    V ours      --cache $C --hour 2026-351-20 --minutes 5 --out $C/ours-5min --no-screen
    V reference --cache $C --hour 2026-351-20 --minutes 5 --out $C/ref-5min \\
                --corner-lut $C/glmtools/glmtools/io/G16_corner_lut_fixedgrid.pickle
    V glmtools  --netcdf $C/glmtools-5min --out $C/glmtools-5min-npz
    V compare   --a $C/ours-5min --b $C/glmtools-5min-npz
    V bench     --cache $C --hour 2026-351-20 --window 2055 --minutes 5

`ours` grids each window with the code in this package (or, with `--code`, any
other copy of `glm_grid.py` — that is how the fixed-stamp baseline is scored:
`git show e3369eb:services/pipeline/src/pipeline/demo/noaa_products/glm_grid.py`).

`glmtools` converts what glmtools wrote into the same sparse files. glmtools
itself runs in a throwaway environment outside the repo; see README.md in
this directory for the exact commands.

`reference` is a second, independent implementation of glmtools' fixed-grid
method, for when glmtools cannot be run and as a cross-check when it can: it
navigates with PROJ's own geostationary projection set on the lightning
ellipsoid (not `glm_grid.fixed_grid_angles`), rebuilds every pixel
quadrilateral from glmtools' corner lookup (not the 1-D tables in
`glm_grid.py`) and intersects it with the grid cells exactly, with shapely. It
shares no gridding code with `glm_grid.py`, only the LCFA reader.

`compare` scores A against B cell by cell on the ABI 2 km full-disk grid.
Energy is compared in fJ; glmtools writes nJ and `glmtools` converts.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import pickle
import re
import resource
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import numpy as np

from pipeline.demo.noaa_products import glm_grid

BUCKET = "https://noaa-goes19.s3.amazonaws.com/"
SAT = "G19"
START = re.compile(r"_s(\d{4})(\d{3})(\d{2})(\d{2})(\d{2})\d_")
FIELDS = ("fed", "toe", "mfa")


# ----------------------------------------------------------------------------- files


def hour_dir(cache: str, hour: str) -> Path:
    return Path(cache).expanduser() / "lcfa" / hour


def fetch(args) -> None:
    year, day, hh = args.hour.split("-")
    prefix = f"GLM-L2-LCFA/{year}/{day}/{hh}/"
    with urllib.request.urlopen(f"{BUCKET}?list-type=2&prefix={prefix}") as response:
        keys = re.findall(r"<Key>([^<]+\.nc)</Key>", response.read().decode())
    target = hour_dir(args.cache, args.hour)
    target.mkdir(parents=True, exist_ok=True)
    for key in keys:
        path = target / key.rsplit("/", 1)[-1]
        if not path.exists():
            urllib.request.urlretrieve(BUCKET + key, path)
    print(f"{len(keys)} files in {target}")


def windows(cache: str, hour: str, minutes: int) -> dict[str, list[Path]]:
    """HHMM of each window's start -> its files, in time order."""
    out: dict[str, list[Path]] = {}
    for path in sorted(hour_dir(cache, hour).glob("OR_GLM-L2-LCFA_*.nc")):
        m = START.search(path.name)
        if m:
            minute = int(m[4]) - int(m[4]) % minutes
            out.setdefault(f"{m[3]}{minute:02d}", []).append(path)
    if not out:
        raise SystemExit(f"no LCFA files under {hour_dir(cache, hour)}: run `fetch` first")
    return out


def save(out: Path, window: str, fed, toe, mfa, extent=None) -> None:
    """One window as a sparse file: flat cell index and the three values.
    `extent` (row0, row1, col0, col1; end-exclusive) says the grids only cover
    part of the full disk; `compare` then scores inside it."""
    lit = np.flatnonzero((fed.reshape(-1) > 0) | (toe.reshape(-1) > 0))
    out.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        out / f"{window}.npz",
        extent=np.array(extent if extent else (0, fed.shape[0], 0, fed.shape[1])),
        cell=lit,
        fed=fed.reshape(-1)[lit],
        toe=toe.reshape(-1)[lit],
        mfa=mfa.reshape(-1)[lit],
    )


# ------------------------------------------------------------------------------ ours


def load_code(path: str | None):
    if not path:
        return glm_grid
    spec = importlib.util.spec_from_file_location("glm_grid_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def grid_with(code, parts, screen: bool):
    if hasattr(code, "merge"):  # the fixed-stamp revision: one merged dict, no screening
        return code.grid(code.merge(parts), SAT)
    return code.grid(parts, SAT, screen=screen)


def ours(args) -> None:
    code = load_code(args.code)
    for window, files in windows(args.cache, args.hour, args.minutes).items():
        started = time.perf_counter()
        parts = [code.read_lcfa(str(f)) for f in files]
        fed, toe, mfa = grid_with(code, parts, not args.no_screen)
        save(Path(args.out).expanduser(), window, fed, toe, mfa)
        print(
            f"{window}: {len(files)} files, {int((fed > 0).sum())} lit cells,"
            f" {time.perf_counter() - started:.1f} s"
        )


# ------------------------------------------------------------------------- reference


def reference_angles(lon, lat, lon_0):
    """Fixed-grid angles by PROJ: `geos` on the lightning ellipsoid, with the
    satellite at its real distance from the earth's centre."""
    import pyproj

    re_, rp = glm_grid.LIGHTNING_ELLIPSOID
    height = glm_grid.A + glm_grid.H - re_
    geocentric = np.arctan((glm_grid.B / glm_grid.A) ** 2 * np.tan(np.radians(lat)))
    on_ellipsoid = np.degrees(np.arctan(np.tan(geocentric) * (re_ / rp) ** 2))
    proj = pyproj.Proj(f"+proj=geos +a={re_} +b={rp} +h={height} +lon_0={lon_0} +sweep=x +units=m")
    x, y = proj(np.asarray(lon, "float64"), on_ellipsoid)
    return np.asarray(x) / height, np.asarray(y) / height


class CornerLookup:
    """glmtools' pixel-corner lookup: corner offsets (microradians) on a
    rectilinear lattice of fixed-grid positions, interpolated bilinearly."""

    def __init__(self, path: str):
        with open(Path(path).expanduser(), "rb") as handle:
            # The lookup ships inside glmtools as a pickle of three numpy arrays.
            # Unpickling runs code, so only ever point this at the file from the
            # glmtools checkout you would run anyway, never at a download.
            x, y, corners = pickle.load(handle)
        if not ((x == x[0]).all() and (y == y[:, :1]).all()):
            raise SystemExit("corner lookup is not on a rectilinear lattice")
        self.x, self.y = x[0] * 1e-6, y[:, 0] * 1e-6
        self.corners = corners * 1e-6  # (ny, nx, 4, 2)

    def quads(self, x, y):
        """(n, 4, 2) corner positions in radians."""
        i = np.clip(np.searchsorted(self.x, x) - 1, 0, self.x.size - 2)
        j = np.clip(np.searchsorted(self.y, y) - 1, 0, self.y.size - 2)
        tx = np.clip((x - self.x[i]) / (self.x[i + 1] - self.x[i]), 0, 1)[:, None, None]
        ty = np.clip((y - self.y[j]) / (self.y[j + 1] - self.y[j]), 0, 1)[:, None, None]
        c = self.corners
        offset = (1 - ty) * ((1 - tx) * c[j, i] + tx * c[j, i + 1]) + ty * (
            (1 - tx) * c[j + 1, i] + tx * c[j + 1, i + 1]
        )
        return offset + np.stack([x, y], axis=1)[:, None, :]


def reference_file(grids, lcfa, lookup: CornerLookup, join_boxes: bool = False) -> None:
    """Grid one file the way glmtools' fixed-grid, split-event path does.

    With `join_boxes`, events are assigned to pixels with `glm_grid.pixel_ids`
    (boxes that touch are one pixel) instead of glmtools' plain boxing; that
    is the one piece of code this then shares with `glm_grid.py`."""
    import shapely

    fed, toe, mfa = grids
    lon_0, x0, y0, cols, rows = glm_grid.GRIDS[SAT]
    if np.asarray(lcfa["event_lat"]).size == 0:
        return
    group_row = {int(g): n for n, g in enumerate(lcfa["group_id"])}
    flash_row = {int(f): n for n, f in enumerate(lcfa["flash_id"])}
    flash = np.array(
        [
            flash_row[int(lcfa["group_parent_flash_id"][group_row[int(g)]])]
            for g in lcfa["event_parent_group_id"]
        ]
    )
    x, y = reference_angles(lcfa["event_lon"], lcfa["event_lat"], lon_0)
    in_view = (np.abs(x) < glm_grid.FIELD_OF_VIEW) & (np.abs(y) < glm_grid.FIELD_OF_VIEW)
    keep = ~np.isin(flash, np.unique(flash[~in_view]))  # glmtools drops the whole flash
    x, y, flash = x[keep], y[keep], flash[keep]
    energy = np.asarray(lcfa["event_energy"], "float64")[keep] * 1e15
    area_km2 = np.asarray(lcfa["flash_area"], "float64") / 1e6
    if x.size == 0:
        return

    # glmtools' event lookup: events boxed at 28 microradians are one pixel
    step = glm_grid.PIXEL_ID_STEP
    box = np.stack([np.floor((x + 0.31) / step), np.floor((y + 0.31) / step)]).astype("int64")
    if join_boxes:
        box = glm_grid.pixel_ids(x, y)[None, :]
    _, pixel = np.unique(box, axis=1, return_inverse=True)
    pixel = pixel.reshape(-1)
    n = int(pixel.max()) + 1
    px, py, pe = np.zeros(n), np.zeros(n), np.zeros(n)
    count = np.zeros(n)
    np.add.at(px, pixel, x)
    np.add.at(py, pixel, y)
    np.add.at(pe, pixel, energy)
    np.add.at(count, pixel, 1)
    px, py = px / count, py / count
    seen: list[set[int]] = [set() for _ in range(n)]
    for p, f in zip(pixel.tolist(), flash.tolist(), strict=True):
        seen[p].add(f)
    flashes = np.array([len(s) for s in seen], "float64")
    smallest = np.array([min(area_km2[list(s)]) for s in seen])

    # pixel quadrilaterals in cell units (column, row), cut by every cell they touch
    quads = lookup.quads(px, py)
    cu = (quads[..., 0] - x0) / glm_grid.SCALE + 0.5
    cv = (y0 - quads[..., 1]) / glm_grid.SCALE + 0.5
    polys = shapely.polygons(np.stack([cu, cv], axis=-1))
    whole = shapely.area(polys)
    c0, r0 = np.floor(cu.min(1)).astype("int64"), np.floor(cv.min(1)).astype("int64")
    span = np.arange(int(max((cu.max(1) - c0).max(), (cv.max(1) - r0).max())) + 1)
    which, dr, dc = (a.reshape(-1) for a in np.meshgrid(np.arange(n), span, span, indexing="ij"))
    r, c = r0[which] + dr, c0[which] + dc
    part = shapely.area(shapely.intersection(polys[which], shapely.box(c, r, c + 1, r + 1)))
    lit = (part > glm_grid.MIN_OVERLAP) & (r >= 0) & (r < rows) & (c >= 0) & (c < cols)
    which, cell, part = which[lit], (r * cols + c)[lit], part[lit]
    np.add.at(fed.reshape(-1), cell, flashes[which] * part)
    np.add.at(toe.reshape(-1), cell, pe[which] * part / whole[which])
    np.minimum.at(mfa.reshape(-1), cell, smallest[which])


def reference(args) -> None:
    lookup = CornerLookup(args.corner_lut)
    for window, files in windows(args.cache, args.hour, args.minutes).items():
        started = time.perf_counter()
        grids = glm_grid.new_grids(SAT)
        for path in files:
            reference_file(grids, glm_grid.read_lcfa(str(path)), lookup, args.join_boxes)
        fed, toe, mfa = grids
        mfa[~np.isfinite(mfa)] = np.nan
        save(Path(args.out).expanduser(), window, fed, toe, mfa)
        print(
            f"{window}: {len(files)} files, {int((fed > 0).sum())} lit cells,"
            f" {time.perf_counter() - started:.1f} s"
        )


# -------------------------------------------------------------------------- glmtools


def glmtools(args) -> None:
    """Convert glmtools' NetCDF grids (one file per frame) to sparse windows."""
    import netCDF4

    _, x0, y0, cols, rows = glm_grid.GRIDS[SAT]
    found = 0
    for path in sorted(Path(args.netcdf).expanduser().glob("*.nc")):
        m = START.search(path.name)
        if not m:
            continue
        with netCDF4.Dataset(path) as nc:
            col = np.rint((np.asarray(nc["x"][:], "float64") - x0) / glm_grid.SCALE).astype(int)
            row = np.rint((y0 - np.asarray(nc["y"][:], "float64")) / glm_grid.SCALE).astype(int)
            if col.min() < 0 or col.max() >= cols or row.min() < 0 or row.max() >= rows:
                raise SystemExit(f"{path.name}: not on the 2 km full-disk grid")
            grids = []
            for name, scale in (
                ("flash_extent_density", 1.0),
                ("total_energy", 1e6),  # nJ -> fJ
                ("minimum_flash_area", 1.0),
            ):
                full = np.zeros((rows, cols), "float32")
                full[np.ix_(row, col)] = np.ma.filled(nc[name][:], 0.0) * scale
                grids.append(full)
        fed, toe, mfa = grids
        extent = (int(row.min()), int(row.max()) + 1, int(col.min()), int(col.max()) + 1)
        mfa = np.where(mfa > 0, mfa, np.nan)
        save(Path(args.out).expanduser(), f"{m[3]}{m[4]}", fed, toe, mfa, extent)
        found += 1
    print(f"{found} glmtools frames converted")


# --------------------------------------------------------------------------- compare


def load(directory: str) -> dict[str, dict[str, np.ndarray]]:
    out = {}
    for path in sorted(Path(directory).expanduser().glob("*.npz")):
        with np.load(path) as data:
            out[path.stem] = {k: data[k] for k in ("extent", "cell", *FIELDS)}
    if not out:
        raise SystemExit(f"no windows under {directory}")
    return out


def align(a, b):
    """Both windows on the union of their lit cells; 0 (NaN for mfa) where
    unlit. Only cells inside both extents count."""
    cols = glm_grid.GRIDS[SAT][3]
    r0, c0 = max(a["extent"][0], b["extent"][0]), max(a["extent"][2], b["extent"][2])
    r1, c1 = min(a["extent"][1], b["extent"][1]), min(a["extent"][3], b["extent"][3])
    cells = np.union1d(a["cell"], b["cell"])
    row, col = cells // cols, cells % cols
    cells = cells[(row >= r0) & (row < r1) & (col >= c0) & (col < c1)]
    out = []
    for side in (a, b):
        inside = np.isin(side["cell"], cells)
        at = np.searchsorted(cells, side["cell"][inside])
        values = {}
        for field in FIELDS:
            full = np.full(cells.size, np.nan if field == "mfa" else 0.0)
            full[at] = side[field][inside]
            values[field] = full
        out.append(values)
    return out


def score(a, b) -> dict:
    """Agreement of A with B over aligned cells (see `align`)."""
    lit_a, lit_b = a["fed"] > 0, b["fed"] > 0
    both = lit_a & lit_b
    out = {
        "cells_a": int(lit_a.sum()),
        "cells_b": int(lit_b.sum()),
        "cells_both": int(both.sum()),
        "csi": float(both.sum() / max((lit_a | lit_b).sum(), 1)),
    }
    for field in ("fed", "toe"):
        va, vb = a[field], b[field]
        diff = np.abs(va - vb)
        out[field] = {
            "sum_ratio": float(va.sum() / vb.sum()) if vb.sum() else float("nan"),
            "pearson_r": float(np.corrcoef(va, vb)[0, 1]) if va.size > 1 else float("nan"),
            "mean_abs_error": float(diff.mean()),
            "mean_abs_error_over_mean": float(diff.mean() / vb.mean()) if vb.mean() else 0.0,
            "within_5pct": float((diff <= 0.05 * vb).mean()),
            "within_20pct": float((diff <= 0.20 * vb).mean()),
            "peak_a": float(va.max()),
            "peak_b": float(vb.max()),
        }
    ma, mb = a["mfa"][both], b["mfa"][both]
    ok = np.isfinite(ma) & np.isfinite(mb) & (mb > 0)
    relative = np.abs(ma[ok] - mb[ok]) / mb[ok]
    out["mfa"] = {
        "cells": int(ok.sum()),
        "within_1pct": float((relative <= 0.01).mean()) if ok.any() else float("nan"),
        "within_10pct": float((relative <= 0.10).mean()) if ok.any() else float("nan"),
    }
    return out


def compare(args) -> None:
    a, b = load(args.a), load(args.b)
    shared = sorted(set(a) & set(b))
    if not shared:
        raise SystemExit(f"no window in both: {sorted(a)[:3]} vs {sorted(b)[:3]}")
    pooled_a = {f: [] for f in FIELDS}
    pooled_b = {f: [] for f in FIELDS}
    per_window = {}
    for window in shared:
        wa, wb = align(a[window], b[window])
        per_window[window] = score(wa, wb)
        for field in FIELDS:
            pooled_a[field].append(wa[field])
            pooled_b[field].append(wb[field])
    total = score(
        {f: np.concatenate(v) for f, v in pooled_a.items()},
        {f: np.concatenate(v) for f, v in pooled_b.items()},
    )
    worst = min(per_window, key=lambda w: per_window[w]["fed"]["pearson_r"])
    report = {
        "a": args.a,
        "b": args.b,
        "windows": len(shared),
        "pooled": total,
        "worst_window_by_fed_r": {worst: per_window[worst]},
    }
    print(json.dumps(report, indent=2))
    if args.json:
        Path(args.json).expanduser().write_text(json.dumps({**report, "per_window": per_window}))


# ----------------------------------------------------------------------------- bench


def bench(args) -> None:
    """Wall time and peak memory of one window, COG included, in this process.
    Run it on its own: the peak is the process's, not the window's."""
    files = windows(args.cache, args.hour, args.minutes)[args.window]
    started = time.perf_counter()
    parts = [glm_grid.read_lcfa(str(f)) for f in files]
    read = time.perf_counter()
    fed, toe, mfa, stats = glm_grid.grid(parts, SAT, with_stats=True)
    gridded = time.perf_counter()
    with tempfile.TemporaryDirectory() as tmp:
        cog = Path(tmp) / "window.tif"
        glm_grid.write_cog(str(cog), fed, toe, mfa, SAT)
        size = cog.stat().st_size
    done = time.perf_counter()
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    stats.pop("gridded", None)
    print(
        json.dumps(
            {
                "window": args.window,
                "files": len(files),
                "read_s": round(read - started, 2),
                "grid_s": round(gridded - read, 2),
                "cog_s": round(done - gridded, 2),
                "total_s": round(done - started, 2),
                # ru_maxrss is bytes on macOS, kilobytes on Linux
                "peak_rss_mb": round(peak / (1e6 if sys.platform == "darwin" else 1e3)),
                "cog_mb": round(size / 1e6, 2),
                "lit_cells": int((fed > 0).sum()),
                **stats,
            },
            indent=2,
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, function, *options):
        sub = commands.add_parser(name)
        sub.set_defaults(function=function)
        for flags, kwargs in options:
            sub.add_argument(*flags, **kwargs)

    cache = (("--cache",), {"required": True, "help": "directory outside the repo"})
    hour = (("--hour",), {"required": True, "help": "YYYY-DDD-HH (UTC), e.g. 2026-351-20"})
    minutes = (("--minutes",), {"type": int, "default": 5})
    out = (("--out",), {"required": True})
    command("fetch", fetch, cache, hour)
    command(
        "ours", ours, cache, hour, minutes, out,
        (("--code",), {"help": "another copy of glm_grid.py to score"}),
        (("--no-screen",), {"action": "store_true", "help": "grid every flash, as glmtools does"}),
    )  # fmt: skip
    command("reference", reference, cache, hour, minutes, out,
            (("--corner-lut",), {"required": True}),
            (("--join-boxes",), {"action": "store_true",
                                 "help": "pixels as glm_grid assigns them"}))  # fmt: skip
    command("glmtools", glmtools, (("--netcdf",), {"required": True}), out)
    command("compare", compare, (("--a",), {"required": True}), (("--b",), {"required": True}),
            (("--json",), {"help": "also write per-window scores here"}))  # fmt: skip
    command("bench", bench, cache, hour, minutes,
            (("--window",), {"required": True, "help": "HHMM of the window's start"}))  # fmt: skip
    args = parser.parse_args()
    args.function(args)


if __name__ == "__main__":
    main()
