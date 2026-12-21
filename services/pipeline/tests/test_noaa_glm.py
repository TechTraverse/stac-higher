"""Gridded GLM lightning (pipeline.demo.noaa_products.glm_grid, GitHub #355).

Covers the physics the grid rests on — the parallax step, the pixel
footprint and how it is shared among grid cells, the screening — and the
1-minute / 5-minute fan-in. All offline; the comparison with glmtools is
`noaa_products/validation/compare_glm.py`, not a test.
"""

from __future__ import annotations

import datetime as dt
import json

import numpy as np
import pytest

from pipeline.demo.noaa_products import glm_grid as g

SAT = "G19"
LON_0, X0, Y0, COLS, ROWS = g.GRIDS[SAT]
PIXEL_KM2 = 64.0


def lcfa(flashes):
    """A synthetic LCFA dict. Each flash is a dict with `events` (a list of
    (lon, lat, energy J)); optional `area` (m^2), `flag`, `group_flag`. One
    group per event."""
    out = {name: [] for name in g.LCFA_VARIABLES}
    group_id = 100
    for flash_id, flash in enumerate(flashes, start=7):
        for lon, lat, energy in flash["events"]:
            out["event_lon"].append(lon)
            out["event_lat"].append(lat)
            out["event_energy"].append(energy)
            out["event_parent_group_id"].append(group_id)
            out["group_id"].append(group_id)
            out["group_parent_flash_id"].append(flash_id)
            out["group_quality_flag"].append(flash.get("group_flag", 0))
            group_id += 1
        out["flash_id"].append(flash_id)
        out["flash_lon"].append(flash["events"][0][0])
        out["flash_lat"].append(flash["events"][0][1])
        out["flash_energy"].append(sum(e for _, _, e in flash["events"]))
        out["flash_area"].append(flash.get("area", PIXEL_KM2 * 1e6))
        out["flash_quality_flag"].append(flash.get("flag", 0))
        out["flash_time_offset_of_first_event"].append(0.0)
        out["flash_time_offset_of_last_event"].append(0.5)
    return {
        **{k: np.array(v) for k, v in out.items()},
        "time_coverage_start": "2026-12-18T22:05:00Z",
    }


NADIR = (LON_0, 0.0, 1e-15)  # one event of 1 fJ at the sub-satellite point
ELSEWHERE = (LON_0 + 20.0, 15.0, 1e-15)


def one_pixel(x, y, flashes=1.0, energy=1.0, min_area=PIXEL_KM2):
    return {
        "x": np.array([x]),
        "y": np.array([y]),
        "energy": np.array([energy]),
        "flashes": np.array([flashes]),
        "min_area": np.array([min_area]),
    }


# ------------------------------------------------------------------------- parallax


def test_on_the_earth_ellipsoid_the_angles_are_the_plain_geostationary_projection():
    pyproj = pytest.importorskip("pyproj")
    lon = np.array([-75.0, -100.0, -40.0, -60.0, -120.0])
    lat = np.array([0.0, 35.0, -30.0, 50.0, -10.0])
    x, y = g.fixed_grid_angles(lon, lat, LON_0, radii=(g.A, g.B))
    px, py = pyproj.Proj(g.crs(SAT))(lon, lat)
    np.testing.assert_allclose(x, np.asarray(px) / g.H, atol=1e-9)
    np.testing.assert_allclose(y, np.asarray(py) / g.H, atol=1e-9)


def test_the_sub_satellite_point_has_no_parallax():
    x, y = g.fixed_grid_angles(LON_0, 0.0, LON_0)
    assert abs(float(x)) < 1e-12 and abs(float(y)) < 1e-12


def test_on_the_equator_the_angle_is_the_closed_form_for_a_point_14_km_up():
    re = g.LIGHTNING_ELLIPSOID[0]
    assert re == pytest.approx(g.A + 14_000.0)
    d = np.radians(40.0)
    expected = np.arctan(re * np.sin(d) / (g.A + g.H - re * np.cos(d)))
    x, y = g.fixed_grid_angles(LON_0 + 40.0, 0.0, LON_0)
    assert float(x) == pytest.approx(expected, abs=1e-12)
    assert float(y) == pytest.approx(0.0, abs=1e-12)


def test_parallax_moves_an_event_away_from_nadir_by_whole_grid_cells():
    lon, lat = LON_0 + 40.0, 30.0
    x, y = g.fixed_grid_angles(lon, lat, LON_0)
    x_ground, y_ground = g.fixed_grid_angles(lon, lat, LON_0, radii=(g.A, g.B))
    assert x > x_ground > 0 and y > y_ground > 0
    cells = np.hypot(x - x_ground, y - y_ground) / g.SCALE
    assert 3.0 < cells < 6.0  # about 9 km at this slant; nothing like zero


def test_the_parallax_step_agrees_with_proj_on_the_lightning_ellipsoid():
    pytest.importorskip("pyproj")
    from pipeline.demo.noaa_products.validation.compare_glm import reference_angles

    rng = np.random.default_rng(0)
    lon = LON_0 + rng.uniform(-55, 55, 200)
    lat = rng.uniform(-50, 50, 200)
    x, y = g.fixed_grid_angles(lon, lat, LON_0)
    rx, ry = reference_angles(lon, lat, LON_0)
    # a thousandth of a 2 km cell
    np.testing.assert_allclose(x, rx, atol=g.SCALE / 1000)
    np.testing.assert_allclose(y, ry, atol=g.SCALE / 1000)


# ------------------------------------------------------------------------ footprint


def test_a_pixel_is_8_km_at_nadir_and_smaller_toward_the_edge_of_the_ccd():
    w, h = g.footprint(0.0, 0.0)
    assert float(w) == pytest.approx(224e-6, rel=0.01)  # 224 microradians = 8 km
    assert float(h) == pytest.approx(224e-6, rel=0.01)
    w_edge, _ = g.footprint(-0.12, 0.0)
    _, h_edge = g.footprint(0.0, 0.12)
    assert float(w_edge) == pytest.approx(181e-6, rel=0.01)
    assert float(h_edge) == pytest.approx(153e-6, rel=0.01)
    # width follows x only, height y only
    assert g.footprint(-0.12, 0.05)[0] == pytest.approx(float(w_edge))
    # beyond the table the outermost size holds
    assert g.footprint(-0.2, 0.2) == pytest.approx(g.footprint(-0.135, 0.135))


def test_the_pixel_tables_cover_the_field_of_view_and_match_in_length():
    assert len(g.PIXEL_X_MRAD) == len(g.PIXEL_WIDTH_URAD)
    assert len(g.PIXEL_Y_MRAD) == len(g.PIXEL_HEIGHT_URAD)
    assert list(g.PIXEL_X_MRAD) == sorted(g.PIXEL_X_MRAD)
    assert list(g.PIXEL_Y_MRAD) == sorted(g.PIXEL_Y_MRAD)
    assert g.PIXEL_X_MRAD[-1] / 1e3 >= g.FIELD_OF_VIEW
    assert g.PIXEL_Y_MRAD[-1] / 1e3 >= g.FIELD_OF_VIEW


def test_a_pixel_is_shared_among_cells_by_the_area_it_covers():
    # centred on the centre of cell (row 2000, col 3000)
    x, y = X0 + 3000 * g.SCALE, Y0 - 2000 * g.SCALE
    w, h = (float(v) for v in g.footprint(x, y))
    grids = g.new_grids(SAT)
    g.accumulate(grids, one_pixel(x, y, flashes=3.0, energy=10.0, min_area=120.0), SAT)
    fed, toe, mfa = grids

    half_w, half_h = w / g.SCALE / 2, h / g.SCALE / 2  # about 2 cells each way

    def profile(half):
        # the centre cell reaches 0.5 either side of the pixel's centre
        edge = int(np.floor(half + 0.5))
        return np.array([half + 0.5 - edge, *[1.0] * (2 * edge - 1), half + 0.5 - edge])

    cols, rows = profile(half_w), profile(half_h)
    expected = np.outer(rows, cols)
    r0, c0 = 2000 - len(rows) // 2, 3000 - len(cols) // 2
    window = (slice(r0, r0 + len(rows)), slice(c0, c0 + len(cols)))
    np.testing.assert_allclose(fed[window], 3.0 * expected, rtol=1e-5)
    np.testing.assert_allclose(toe[window], 10.0 * expected / expected.sum(), rtol=1e-5)
    assert int((fed > 0).sum()) == expected.size  # nothing lit outside it
    assert float(fed.sum()) == pytest.approx(3.0 * (w / g.SCALE) * (h / g.SCALE), rel=1e-5)
    assert float(toe.sum()) == pytest.approx(10.0, rel=1e-5)  # energy is conserved
    assert set(np.unique(mfa[window])) == {np.float32(120.0)}
    assert not np.isfinite(mfa[r0 - 1, c0])


def test_a_pixel_near_the_edge_of_the_view_lights_fewer_cells_than_one_at_nadir():
    def lit(x, y):
        grids = g.new_grids(SAT)
        g.accumulate(grids, one_pixel(x, y), SAT)
        return int((grids[0] > 0.5).sum())

    # both centred on a corner shared by four cells (0, 0 is one)
    assert lit(0.0, 0.0) == 16  # 8 km over 2 km cells: the old 4 x 4 stamp
    corner = round(0.12 / g.SCALE) * g.SCALE
    assert lit(-corner, corner) <= 9  # 181 x 153 microradians: 3.2 x 2.7 cells


def test_a_pixel_hanging_over_the_edge_of_the_grid_is_clipped_not_wrapped():
    grids = g.new_grids(SAT)
    g.accumulate(grids, one_pixel(X0, Y0), SAT)  # centred on the corner cell
    fed = grids[0]
    assert fed[0, 0] == pytest.approx(1.0)
    assert fed[:, -1].sum() == 0 and fed[-1, :].sum() == 0
    w, h = (float(v) / g.SCALE for v in g.footprint(X0, Y0))
    on_grid = int(np.ceil(w / 2 + 0.5)) * int(np.ceil(h / 2 + 0.5))
    assert int((fed > 0).sum()) == on_grid  # only the quarter that is on the grid
    assert float(fed.sum()) == pytest.approx((w / 2 + 0.5) * (h / 2 + 0.5), rel=1e-5)


# -------------------------------------------------------------------------- gridding


def test_a_flash_counts_once_per_pixel_and_flashes_add():
    two_events = {"events": [NADIR, NADIR], "area": 200e6}
    other = {"events": [NADIR], "area": 90e6}
    events, stats = g.prepare(lcfa([two_events, other]), SAT)
    pix = g.pixels(events)
    assert pix["flashes"].tolist() == [2.0]  # two flashes, not three events
    assert pix["energy"].tolist() == pytest.approx([3.0])  # fJ, every event
    assert pix["min_area"].tolist() == [90.0]  # km^2, the smaller flash
    assert stats["flashes_gridded"] == 2 and stats["events_gridded"] == 3


def test_grid_adds_files_and_keeps_the_smallest_flash():
    first = lcfa([{"events": [NADIR], "area": 300e6}])
    second = lcfa([{"events": [NADIR], "area": 70e6}, {"events": [ELSEWHERE]}])
    fed, toe, mfa, stats = g.grid([first, second, lcfa([])], SAT, with_stats=True)
    # the same flash id in two files is two flashes: ids are per file
    assert float(fed.max()) == pytest.approx(2.0)
    assert float(toe.sum()) == pytest.approx(3.0, rel=1e-5)
    core = fed == fed.max()
    assert set(np.unique(mfa[core])) == {np.float32(70.0)}
    assert np.isnan(mfa[fed == 0]).all() and np.isfinite(mfa[fed > 0]).all()
    assert stats["flashes"] == 3 and stats["flashes_gridded"] == 3
    # a single dict is a window of one file
    alone = g.grid(first, SAT)
    assert float(alone[0].max()) == pytest.approx(1.0)


def test_an_empty_file_grids_to_nothing():
    fed, toe, mfa = g.grid(lcfa([]), SAT)
    assert fed.sum() == 0 and toe.sum() == 0 and np.isnan(mfa).all()


# ------------------------------------------------------------------------- screening


def test_out_of_order_flashes_and_groups_are_dropped_but_oversized_ones_are_kept():
    data = lcfa(
        [
            {"events": [NADIR], "flag": 1},  # events out of time order
            {"events": [NADIR], "flag": 3},  # event count over threshold: real lightning
            {"events": [NADIR], "flag": 5},  # duration over threshold: real lightning
            {"events": [ELSEWHERE], "group_flag": 1},
        ]
    )
    events, stats = g.prepare(data, SAT)
    assert stats["flashes_degraded"] == 3
    assert stats["flashes_out_of_order"] == 1
    assert stats["gridded"].tolist() == [False, True, True, False]
    assert events["x"].size == 2
    _, unscreened = g.prepare(data, SAT, screen=False)
    assert unscreened["gridded"].all()


def test_a_flash_with_an_event_outside_the_field_of_view_is_dropped_whole():
    beyond = (LON_0 + 75.0, 0.0, 1e-15)  # past the limb of the CCD's view
    assert abs(float(g.fixed_grid_angles(beyond[0], 0.0, LON_0)[0])) > g.FIELD_OF_VIEW
    events, stats = g.prepare(lcfa([{"events": [NADIR, beyond]}, {"events": [NADIR]}]), SAT)
    assert stats["flashes_outside_view"] == 1
    assert stats["gridded"].tolist() == [False, True]
    assert events["x"].size == 1


def test_events_whose_group_or_flash_is_missing_are_dropped():
    data = lcfa([{"events": [NADIR, NADIR]}])
    data["event_parent_group_id"] = np.array([100, 999])
    events, stats = g.prepare(data, SAT)
    assert events["x"].size == 1 and stats["events_gridded"] == 1


def repeats(n, at=NADIR):
    """n flashes, each a single event at `at`: one-pixel flashes."""
    return [{"events": [at]} for _ in range(n)]


#: A flash over two pixels next to NADIR's (within ISOLATION_RADIUS of it,
#: but not on it): real lightning nearby.
STORM = {"events": [(LON_0 + 0.08, 0.0, 1e-15), (LON_0 + 0.16, 0.0, 1e-15)], "area": 128e6}


def test_a_pixel_with_many_one_pixel_flashes_is_screened_even_inside_a_storm():
    _, below = g.prepare(lcfa([*repeats(g.REPEAT_LIMIT - 1), STORM]), SAT)
    assert below["flashes_repeating_pixel"] == 0 and below["gridded"].all()

    events, stats = g.prepare(lcfa([*repeats(g.REPEAT_LIMIT), STORM]), SAT)
    assert stats["flashes_repeating_pixel"] == g.REPEAT_LIMIT
    assert stats["gridded"].tolist() == [False] * g.REPEAT_LIMIT + [True]  # the storm stays
    assert events["x"].size == 2
    assert stats["noisy_spots"].shape == (1, 2)

    _, unscreened = g.prepare(lcfa(repeats(g.REPEAT_LIMIT)), SAT, screen=False)
    assert unscreened["gridded"].all()


def test_an_isolated_pixel_is_screened_at_fewer_one_pixel_flashes():
    _, few = g.prepare(lcfa(repeats(g.ISOLATED_LIMIT - 1)), SAT)
    assert few["flashes_repeating_pixel"] == 0
    _, alone = g.prepare(lcfa(repeats(g.ISOLATED_LIMIT)), SAT)
    assert alone["flashes_repeating_pixel"] == g.ISOLATED_LIMIT
    assert not alone["gridded"].any()
    # the same count with lightning nearby is a storm making small flashes
    _, stormy = g.prepare(lcfa([*repeats(g.ISOLATED_LIMIT), STORM]), SAT)
    assert stormy["flashes_repeating_pixel"] == 0 and stormy["gridded"].all()


def test_a_noisy_pixel_found_in_one_file_is_screened_in_the_rest_of_the_window():
    caught = lcfa(repeats(g.ISOLATED_LIMIT))  # caught on its own
    leftover = lcfa(repeats(1))  # too few to tell on its own
    under_a_storm = lcfa([*repeats(1), STORM])  # not isolated: kept
    *_, stats = g.grid([caught, leftover, under_a_storm], SAT, with_stats=True)
    assert stats["flashes_repeating_pixel"] == g.ISOLATED_LIMIT + 1
    assert stats["flashes_gridded"] == 2  # under_a_storm's two flashes
    # a file on its own has nothing to learn from
    _, _, _, alone = g.grid(leftover, SAT, with_stats=True)
    assert alone["flashes_repeating_pixel"] == 0 and alone["flashes_gridded"] == 1
    # without screening nothing is dropped
    _, _, _, raw = g.grid([caught, leftover], SAT, screen=False, with_stats=True)
    assert raw["flashes_gridded"] == g.ISOLATED_LIMIT + 1


def test_events_of_one_pixel_either_side_of_a_box_edge_are_one_pixel():
    edge = 15000 * g.PIXEL_ID_STEP - 0.31  # a box edge, about 0.11 rad east
    x = np.array([edge - 3e-6, edge + 3e-6, edge + 150e-6, edge + 153e-6])
    y = np.full(4, 0.01)
    ids = g.pixel_ids(x, y)
    assert ids[0] == ids[1]  # straddles the edge: one pixel
    assert ids[2] == ids[3] and ids[2] != ids[0]  # 150 microradians on: the next pixel
    # gridded, one flash seen by one pixel lights each cell once, not twice
    events = {
        "x": x[:2],
        "y": y[:2],
        "energy": np.ones(2),
        "flash": np.zeros(2, "int64"),
        "pixel": ids[:2],
        "area": np.array([PIXEL_KM2]),
    }
    pix = g.pixels(events)
    assert pix["flashes"].tolist() == [1.0]
    grids = g.new_grids(SAT)
    g.accumulate(grids, pix, SAT)
    assert float(grids[0].max()) == pytest.approx(1.0)


# --------------------------------------------------------------------------- reading


def test_read_lcfa_repairs_zero_energy_and_overflowed_area(tmp_path):
    netCDF4 = pytest.importorskip("netCDF4")
    path = tmp_path / "lcfa.nc"
    with netCDF4.Dataset(path, "w") as nc:
        nc.time_coverage_start = "2026-12-17T20:00:00.0Z"
        nc.createDimension("number_of_events", 2)
        nc.createDimension("number_of_groups", 2)
        nc.createDimension("number_of_flashes", 2)
        for name in g.LCFA_VARIABLES:
            dim = {"e": "number_of_events", "g": "number_of_groups", "f": "number_of_flashes"}[
                name[0]
            ]
            if name == "event_energy":
                var = nc.createVariable(name, "u2", (dim,), fill_value=65535)
                var.scale_factor, var.add_offset = np.float32(2e-17), np.float32(3e-16)
                var[:] = np.array([3e-16, 5e-15])  # the first packs to 0: "zero energy"
            elif name == "flash_area":
                var = nc.createVariable(name, "u2", (dim,), fill_value=65535)
                var.scale_factor, var.add_offset = np.float32(152601.86), np.float32(0.0)
                var[:] = np.ma.masked_array([152601.86 * 400, 0.0], mask=[False, True])
            else:
                nc.createVariable(name, "f8", (dim,))[:] = np.array([1.0, 2.0])
    data = g.read_lcfa(str(path))
    assert data["event_energy"][0] == pytest.approx(0.5 * 3.2e-16, rel=1e-3)
    assert data["event_energy"][1] == pytest.approx(5e-15, rel=1e-2)
    assert data["flash_area"][0] == pytest.approx(152601.86 * 400, rel=1e-4)
    assert data["flash_area"][1] == pytest.approx(152601.86 * 65535, rel=1e-4)


# --------------------------------------------------------------------------- windows


def test_window_of_floors_to_the_window_length():
    when = dt.datetime(2026, 12, 18, 22, 9, 40, tzinfo=dt.UTC)
    begin, end = g.window_of(when)
    assert (begin.minute, end.minute, begin.second) == (5, 10, 0)
    begin, end = g.window_of(when, minutes=1)
    assert (begin.minute, end.minute, begin.second) == (9, 10, 0)


def test_only_a_windows_last_file_triggers_it():
    at = dt.datetime(2026, 12, 18, 22, 9, tzinfo=dt.UTC)
    last = [g.is_last_file(at.replace(second=s), minutes=1) for s in (0, 20, 40)]
    assert last == [False, False, True]
    assert g.is_last_file(at.replace(second=40), minutes=5)  # 22:09:40 ends 22:05-22:10
    assert not g.is_last_file(at.replace(minute=8, second=40), minutes=5)


def test_a_window_is_listed_one_minute_prefix_at_a_time_across_the_hour():
    begin = dt.datetime(2026, 12, 18, 23, 59, tzinfo=dt.UTC)
    assert g.window_prefixes("p/OR_GLM-L2-LCFA_G19_s", begin, 1) == [
        "p/OR_GLM-L2-LCFA_G19_s20263522359"
    ]
    five = g.window_prefixes("s", begin.replace(minute=55), 5)
    assert five == [f"s202635223{m}" for m in (55, 56, 57, 58, 59)]
    assert g.window_prefixes("s", begin, 2)[1] == "s20263530000"


class FakeS3:
    """Enough of boto3's S3 client for one fan-in run."""

    def __init__(self, manifest, keys):
        self.manifest, self.keys = manifest, sorted(keys)
        self.uploaded, self.items = [], {}

    def get_object(self, *, Bucket, Key):
        return {"Body": type("Body", (), {"read": lambda _: json.dumps(self.manifest).encode()})()}

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def paginate(self, *, Bucket, Prefix):
        return [{"Contents": [{"Key": k} for k in self.keys if k.startswith(Prefix)]}]

    def download_file(self, bucket, key, path):
        open(path, "w").close()

    def upload_file(self, path, bucket, key):
        self.uploaded.append(key)

    def put_object(self, *, Bucket, Key, Body):
        self.items[Key] = json.loads(Body)


def lcfa_id(start):
    return f"OR_GLM-L2-LCFA_G19_s{start}_e{start}_c{start}"


def run_window(monkeypatch, mode, stored, trigger):
    """Run the fan-in for the item `trigger`, with the files `stored` in the
    source collection. Returns the fake client."""
    boto3 = pytest.importorskip("boto3")
    root = "assets/goes19-glm-lcfa/"
    keys = [f"{root}{lcfa_id(s)}/{lcfa_id(s)}.nc" for s in stored]
    item = {
        "id": lcfa_id(trigger),
        "collection": "goes19-glm-lcfa",
        "geometry": None,
        "bbox": [-141.0, -54.0, -9.0, 54.0],
        "properties": {"platform": "goes-19"},
    }
    asset = {"bucket": "data", "key": f"{root}{lcfa_id(trigger)}/{lcfa_id(trigger)}.nc"}
    manifest = {"batch_id": "b", "items": [{"item": item, "assets": {"data": asset}}]}
    s3 = FakeS3(manifest, keys)
    monkeypatch.setattr(boto3, "client", lambda _name: s3)
    monkeypatch.setattr(g, "read_lcfa", lambda _path: lcfa([{"events": [NADIR]}]))
    monkeypatch.setattr(g, "write_cog", lambda path, *_: open(path, "w").close())
    monkeypatch.setenv("STAC_HIGHER_OUTPUT_BUCKET", "out")
    monkeypatch.setenv("STAC_HIGHER_OUTPUT_PREFIX", "runs/1/")
    monkeypatch.setenv("STAC_HIGHER_INPUT_MANIFEST", "runs/1/manifest.json")
    g.window_main(mode)
    return s3


def minute_files(minute):
    return [f"2026352{minute}{second}0" for second in ("00", "20", "40")]


def test_the_one_minute_window_gathers_its_three_files(monkeypatch):
    stored = minute_files("2209") + minute_files("2210")
    s3 = run_window(monkeypatch, "1min", stored, trigger="20263522209400")
    assert s3.uploaded == ["runs/1/G19_GLM_20261218T2209_1min.tif"]
    (item,) = s3.items.values()
    props = item["properties"]
    assert item["id"] == "G19_GLM_20261218T2209_1min"
    assert (props["start_datetime"], props["end_datetime"]) == (
        "2026-12-18T22:09:00Z",
        "2026-12-18T22:10:00Z",
    )
    assert (props["glm:files"], props["glm:files_expected"]) == (3, 3)
    assert props["glm:flash_count"] == 3 and props["glm:max_flash_extent_density"] == 3.0
    assert [link["href"].rsplit("_s", 1)[1][:14] for link in item["links"]] == minute_files("2209")


def test_a_file_that_is_not_the_windows_last_writes_nothing(monkeypatch):
    s3 = run_window(monkeypatch, "1min", minute_files("2209"), trigger="20263522209200")
    assert not s3.items and not s3.uploaded


def test_a_one_minute_window_missing_two_files_is_skipped_and_one_is_reported(monkeypatch):
    s3 = run_window(monkeypatch, "1min", ["20263522209400"], trigger="20263522209400")
    assert not s3.items
    s3 = run_window(monkeypatch, "1min", minute_files("2209")[1:], trigger="20263522209400")
    (item,) = s3.items.values()
    assert item["properties"]["glm:files"] == 2


def test_the_five_minute_window_still_gathers_fifteen_files(monkeypatch):
    stored = [s for m in ("2205", "2206", "2207", "2208", "2209", "2210") for s in minute_files(m)]
    s3 = run_window(monkeypatch, "5min", stored, trigger="20263522209400")
    (item,) = s3.items.values()
    assert item["id"] == "G19_GLM_20261218T2205_5min"
    assert item["properties"]["glm:files"] == 15 and len(item["links"]) == 15
    assert item["properties"]["glm:max_flash_extent_density"] == 15.0
    assert set(g.WINDOWS) == {"1min", "5min"}
