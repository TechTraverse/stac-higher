"""The GOES fire worked example's detection rules and its scoring harness
(pipeline.demo.noaa_products.fire, GitHub #354).

One test per rule of `fire.detect()`, on synthetic scenes; the S3-listing
side of the process is in test_noaa_products_demo.py. Nothing here touches
the network: the harness's NODD listing is replaced by a fake.
"""

from __future__ import annotations

import datetime as dt
import math
from pathlib import Path

import numpy as np
import pytest

from pipeline.demo.noaa_products import fire, seed
from pipeline.demo.noaa_products.validation import score_fire

GRID = {
    "h": 35786023.0,
    "lon_0": -75.0,
    "a": 6378137.0,
    "b": 6356752.31414,
    "sweep": "x",
    "x_scale": 5.6e-05,
    "y_scale": -5.6e-05,
    # GOES-R band 7 Planck constants (mW m-2 sr-1 (cm-1)-1 and K)
    "planck": (2.02263e05, 3.69819e03, 0.43361, 0.99939),
}


def scene(shape=(60, 60), surface_k=288.0, sun=60.0, seed_=0):
    """Clear, flat ground: 11.2 um at `surface_k`, 3.9 um 2 K above it."""
    rng = np.random.default_rng(seed_)
    bt14 = (surface_k + rng.normal(0, 0.5, shape)).astype("float32")
    bt7 = (bt14 + 2.0 + rng.normal(0, 0.5, shape)).astype("float32")
    return bt7, bt14, (bt14 - 1.0).astype("float32"), np.full(shape, sun, "float32")


def fires(table):
    return list(zip(table["row"].tolist(), table["col"].tolist(), strict=True))


# --------------------------------------------------------------------------- #
# day / night / terminator
# --------------------------------------------------------------------------- #


def test_day_weight_is_one_by_day_zero_at_night_and_continuous_between():
    sza = np.array([0.0, 80.0, 85.0, 89.9, 90.0, 120.0, np.nan], dtype="float32")
    w = fire.day_weight(sza)
    assert w[0] == 1.0 and w[1] == pytest.approx(1.0)
    assert w[2] == pytest.approx(math.cos(math.radians(85)) / math.cos(math.radians(80)), abs=1e-4)
    assert 0.0 < w[3] < 0.02
    assert w[4] == pytest.approx(0.0, abs=1e-6) and w[5] == 0.0
    assert w[6] == 0.0  # unknown sun angle: night thresholds
    assert fire.blend(285.0, 295.0, w[2]) == pytest.approx(290.0, abs=0.05)


@pytest.mark.parametrize(
    ("sun", "found"),
    [(120.0, True), (85.0, True), (82.0, False), (60.0, False)],
)
def test_the_minimum_temperature_moves_across_the_terminator_instead_of_switching(sun, found):
    # 292 K at 3.9 um over 280 K ground: above the night minimum (285 K),
    # below the day one (295 K); between 80 and 90 degrees the minimum slides
    bt7, bt14, bt15, sza = scene(surface_k=278.0, sun=sun)
    bt7[30, 30] = 292.0
    _, table = fire.detect(bt7, bt14, bt15, sza)
    assert (fires(table) == [(30, 30)]) is found


# --------------------------------------------------------------------------- #
# context: cloud and background
# --------------------------------------------------------------------------- #


def test_detect_finds_a_hot_pixel_and_nothing_else():
    bt7, bt14, bt15, sza = scene()
    bt7[30, 30] = 325.0
    mask, table = fire.detect(bt7, bt14, bt15, sza)
    assert fires(table) == [(30, 30)]
    assert mask[30, 30] == fire.FIRE_HIGH and table["confidence"][0] == "high"
    assert table["bg_bt_3p9_k"][0] == pytest.approx(290.0, abs=0.5)
    assert (mask == fire.NO_FIRE).sum() == mask.size - 1


def test_background_leaves_out_other_hot_pixels():
    bt7, bt14, _, sza = scene()
    bt7[30, 30] = bt7[30, 33] = bt7[33, 30] = 345.0
    c = fire.context(bt7, bt14, sza)
    assert c["m7"][30, 30] == pytest.approx(290.0, abs=0.5)
    assert c["s7"][30, 30] < 1.5


def test_background_falls_back_to_a_wider_window_inside_cloud():
    bt7, bt14, _, sza = scene(shape=(80, 80))
    bt14[28:53, 28:53] = 240.0  # 25 x 25 cold deck: the 15 x 15 window sees only cloud
    bt7[28:53, 28:53] = 245.0
    bt14[40, 40], bt7[40, 40] = 288.0, 330.0
    c = fire.context(bt7, bt14, sza)
    narrow, _ = fire.background(bt7, c["valid"] & ~c["cloud"])
    assert np.isnan(narrow[40, 40])
    assert c["m7"][40, 40] == pytest.approx(290.0, abs=0.5)


def test_bright_2p2_um_pixels_are_cloud_by_day_only():
    bt7, bt14, _, sza = scene()
    refl = np.full(bt7.shape, 0.05, "float32")
    refl[5, 5] = 0.40  # sun at 60 degrees: 0.40 / cos = 0.8, a cloud
    assert fire.context(bt7, bt14, sza, refl)["cloud"][5, 5]
    assert not fire.context(bt7, bt14, np.full_like(sza, 120.0), refl)["cloud"][5, 5]
    assert fire.context(bt7, bt14, sza, refl)["mr"][30, 30] == pytest.approx(0.05, abs=1e-3)


def test_detect_masks_cold_cloud_and_fill():
    bt7, bt14, bt15, sza = scene()
    bt14[:10, :] = 240.0
    bt7[:10, :] = 245.0
    bt7[5, 30] = 330.0  # hot, but on a pixel that is cold at 11.2 um
    bt7[50, 50] = np.nan
    mask, table = fire.detect(bt7, bt14, bt15, sza)
    assert (mask[:10, :] == fire.CLOUD).all()
    assert mask[50, 50] == fire.NODATA
    assert table["row"].size == 0


# --------------------------------------------------------------------------- #
# cloud edges
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(("bt7_k", "found"), [(302.0, False), (325.0, True)])
def test_a_weak_fire_among_cloudy_neighbours_is_rejected_a_strong_one_kept(bt7_k, found):
    bt7, bt14, bt15, sza = scene()
    bt14[:10, :] = 240.0
    bt7[:10, :] = 245.0
    bt7[10, 30] = bt7_k  # 10 of the surrounding 25 pixels are cloud
    _, table = fire.detect(bt7, bt14, bt15, sza)
    assert (fires(table) == [(10, 30)]) is found
    if found:
        assert table["confidence"][0] == "high"


def test_a_weak_fire_two_rows_from_the_cloud_edge_is_kept_at_low_confidence():
    bt7, bt14, bt15, sza = scene()
    bt14[:10, :] = 240.0
    bt7[:10, :] = 245.0
    bt7[11, 30] = 302.0  # 5 cloudy neighbours: allowed, but flagged
    _, table = fire.detect(bt7, bt14, bt15, sza)
    assert fires(table) == [(11, 30)]
    assert table["confidence"][0] == "low"


@pytest.mark.parametrize(("bt7_k", "found"), [(300.0, False), (325.0, True)])
def test_a_pixel_colder_than_its_background_at_11_um_needs_a_strong_excess(bt7_k, found):
    bt7, bt14, bt15, sza = scene()
    bt14[30, 30] = 283.0  # 5 K colder than the ground around it: a cloud edge
    bt7[30, 30] = bt7_k
    _, table = fire.detect(bt7, bt14, bt15, sza)
    assert (fires(table) == [(30, 30)]) is found


# --------------------------------------------------------------------------- #
# the reflective band: reflected sunlight, glint, night glow
# --------------------------------------------------------------------------- #


def test_an_excess_explained_by_reflected_sunlight_is_not_a_fire():
    bt7, bt14, bt15, sza = scene()
    bt7[20, 20] = bt7[40, 40] = 305.0  # both 15 K above the background
    refl = np.full(bt7.shape, 0.10, "float32")
    refl[20, 20] = 0.25  # 0.15 brighter at 2.2 um: 150 x 0.15 = 22 K explained
    refl[40, 40] = 0.12  # 3 K explained
    mask, table = fire.detect(bt7, bt14, bt15, sza, refl=refl)
    assert fires(table) == [(40, 40)]
    assert table["reflectance_2p2"][0] == pytest.approx(0.12)
    assert table["bg_reflectance_2p2"][0] == pytest.approx(0.10, abs=1e-3)
    assert mask[20, 20] == fire.CLOUD  # 0.25 / cos(60) = 0.5


def test_the_reflected_sunlight_test_does_not_apply_at_night():
    bt7, bt14, bt15, sza = scene(sun=120.0)
    bt7[20, 20] = 305.0
    refl = np.zeros(bt7.shape, "float32")
    refl[20, 20] = 0.25
    _, table = fire.detect(bt7, bt14, bt15, sza, refl=refl)
    assert fires(table) == [(20, 20)]


def test_a_2p2_um_glow_at_night_raises_confidence():
    bt7, bt14, bt15, sza = scene(sun=120.0)
    bt7[20, 20] = bt7[40, 40] = 302.0  # 12 K excess: not STRONG
    refl = np.zeros(bt7.shape, "float32")
    refl[20, 20] = 0.02
    _, table = fire.detect(bt7, bt14, bt15, sza, refl=refl)
    assert dict(zip(fires(table), table["confidence"].tolist(), strict=True)) == {
        (20, 20): "high",
        (40, 40): "nominal",
    }


@pytest.mark.parametrize(("sun", "found"), [(60.0, False), (120.0, True)])
def test_sun_glint_is_rejected_while_the_sun_is_up(sun, found):
    bt7, bt14, bt15, sza = scene(sun=sun)
    bt7[30, 30] = 340.0
    glint = np.full(bt7.shape, 40.0, "float32")
    glint[30, 30] = 4.0
    _, table = fire.detect(bt7, bt14, bt15, sza, glint=glint)
    assert (fires(table) == [(30, 30)]) is found


def test_glint_angle_is_zero_where_sun_and_satellite_mirror_each_other():
    # equinox, sun overhead at 75 W at about 17:07 UTC: the sub-satellite point
    when = dt.datetime(2026, 3, 20, 17, 7, tzinfo=dt.UTC)
    lon = np.array([[-75.0, -100.0]], dtype="float32")
    lat = np.array([[0.0, 0.0]], dtype="float32")
    glint = fire.glint_angle(lon, lat, when, GRID)
    sza = fire.solar_zenith(lon, lat, when)
    assert glint[0, 0] == pytest.approx(sza[0, 0], abs=0.1) and glint[0, 0] < 1.0
    # 25 degrees west: sun 25 degrees one side of vertical, satellite ~29 the other
    assert glint[0, 1] == pytest.approx(sza[0, 1] + 29.2, abs=0.5)


# --------------------------------------------------------------------------- #
# the previous scan
# --------------------------------------------------------------------------- #


def test_a_weak_detection_absent_from_the_previous_scan_is_a_low_confidence_transient():
    bt7, bt14, bt15, sza = scene()
    previous = bt7.copy()
    bt7[30, 30] = 300.0
    _, table = fire.detect(bt7, bt14, bt15, sza, previous)
    assert fires(table) == [(30, 30)]
    assert not table["persistent"][0] and table["confidence"][0] == "low"
    assert table["bt_3p9_change_k"][0] == pytest.approx(300.0 - previous[30, 30])


def test_warmth_next_door_in_the_previous_scan_makes_a_detection_persistent():
    bt7, bt14, bt15, sza = scene()
    previous = bt7.copy()
    previous[31, 29] = 298.0  # the fire was one pixel away five minutes ago
    bt7[30, 30] = 300.0
    _, table = fire.detect(bt7, bt14, bt15, sza, previous)
    assert table["persistent"][0] and table["confidence"][0] == "nominal"


def test_a_strong_detection_needs_no_history_and_no_history_means_persistent():
    bt7, bt14, bt15, sza = scene()
    previous = bt7.copy()
    bt7[30, 30] = 325.0
    _, table = fire.detect(bt7, bt14, bt15, sza, previous)
    assert table["persistent"][0] and table["confidence"][0] == "high"
    bt7[30, 30] = 300.0
    _, table = fire.detect(bt7, bt14, bt15, sza)
    assert table["persistent"][0] and "bt_3p9_change_k" not in table
    _, table = fire.detect(bt7, bt14, bt15, sza, np.full_like(previous, np.nan))
    assert table["persistent"][0]


def test_max3_takes_the_neighbourhood_maximum_and_ignores_fill():
    a = np.array([[1.0, np.nan, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 5.0]], dtype="float32")
    out = fire.max3(a)
    assert out[0, 0] == 1.0 and out[1, 1] == 5.0 and out[0, 2] == 0.0
    assert np.isnan(fire.max3(np.full((2, 2), np.nan, "float32"))).all()


# --------------------------------------------------------------------------- #
# fire radiative power
# --------------------------------------------------------------------------- #


def planck_3p89(kelvin):
    """Black-body radiance at 3.89 um (W m-2 sr-1 um-1), written out."""
    return 1.191042e8 / 3.89**5 / math.expm1(1.4387752e4 / (3.89 * kelvin))


def test_band_7_radiance_matches_planck():
    assert fire.radiance_3p9(300.0, GRID) == pytest.approx(planck_3p89(300.0), rel=0.03)
    assert fire.radiance_3p9(400.0, GRID) == pytest.approx(planck_3p89(400.0), rel=0.03)


def test_fire_radiative_power_is_the_mir_radiance_method():
    area = 4.0e6  # m2
    frp = fire.fire_radiative_power(
        np.array([400.0, 300.0, 295.0, 400.0]), np.array([300.0, 300.0, 300.0, np.nan]), area, GRID
    )
    expected = area * (5.670374e-8 / 3.0e-9) * (planck_3p89(400.0) - planck_3p89(300.0)) * 1e-6
    assert frp[0] == pytest.approx(expected, rel=0.03)
    assert 850.0 < frp[0] < 1000.0  # MW
    assert frp[1] == 0.0 and frp[2] == 0.0  # never negative
    assert np.isnan(frp[3])  # no background, no number


def test_pixel_area_at_the_sub_satellite_point_is_two_km_squared():
    pytest.importorskip("pyproj")
    grid = {**GRID, "x_offset": -5.6e-05 * 2, "y_offset": 5.6e-05 * 2, "shape": (5, 5)}
    area = fire.pixel_area_m2(grid)
    assert area[2, 2] == pytest.approx((5.6e-05 * GRID["h"]) ** 2, rel=0.01)  # 4.02 km2


# --------------------------------------------------------------------------- #
# reading
# --------------------------------------------------------------------------- #


def test_block_mean_averages_whole_blocks_and_skips_fill():
    a = np.array([[1, 3, np.nan, np.nan], [5, 7, np.nan, 8]], dtype="float32").repeat(2, axis=0)
    out = fire.block_mean(a, (2, 2))
    assert out[0, 0] == pytest.approx(2.0) and out[1, 0] == pytest.approx(6.0)
    assert np.isnan(out[0, 1]) and out[1, 1] == pytest.approx(8.0)
    assert fire.block_mean(a, a.shape) is not a and fire.block_mean(a, a.shape).shape == a.shape
    with pytest.raises(ValueError, match="cannot average"):
        fire.block_mean(a, (3, 3))


def l1b_file(path, rad, **scalars):
    netCDF4 = pytest.importorskip("netCDF4")
    with netCDF4.Dataset(path, "w") as nc:
        nc.createDimension("y", rad.shape[0])
        nc.createDimension("x", rad.shape[1])
        nc.createVariable("Rad", "f4", ("y", "x"), fill_value=-1.0)[:] = rad
        for axis, scale in (("x", 5.6e-05), ("y", -5.6e-05)):
            var = nc.createVariable(axis, "i2", (axis,))
            var.set_auto_maskandscale(False)
            var.scale_factor, var.add_offset = scale, -scale * 2
            var[:] = np.arange(rad.shape[1] if axis == "x" else rad.shape[0])
        proj = nc.createVariable("goes_imager_projection", "i4")
        proj.perspective_point_height = GRID["h"]
        proj.longitude_of_projection_origin = GRID["lon_0"]
        proj.semi_major_axis, proj.semi_minor_axis = GRID["a"], GRID["b"]
        proj.sweep_angle_axis = "x"
        for name, value in scalars.items():
            nc.createVariable(name, "f8")[:] = value
    return path


def test_read_l1b_keeps_the_planck_constants_frp_needs(tmp_path):
    fk1, fk2, bc1, bc2 = GRID["planck"]
    rad = np.full((4, 4), 0.5, "float32")
    rad[0, 0] = -1.0  # fill
    path = l1b_file(
        tmp_path / "c07.nc", rad, planck_fk1=fk1, planck_fk2=fk2, planck_bc1=bc1, planck_bc2=bc2
    )
    bt, grid = fire.read_l1b(path)
    assert grid["planck"] == pytest.approx(GRID["planck"]) and grid["shape"] == (4, 4)
    assert np.isnan(bt[0, 0]) and 280.0 < bt[1, 1] < 300.0
    # the radiance of that temperature, converted to per-micrometre units
    wavenumber = (fk1 / fire.PLANCK_C1) ** (1 / 3)
    expected = 0.5e-3 * wavenumber**2 / 1e4
    assert fire.radiance_3p9(bt[1, 1], grid) == pytest.approx(expected, rel=1e-3)


def test_read_reflectance_scales_by_kappa0_and_averages_onto_the_2_km_grid(tmp_path):
    rad = np.arange(16, dtype="float32").reshape(4, 4)
    path = l1b_file(tmp_path / "c05.nc", rad, kappa0=0.01)
    out = fire.read_reflectance(path, (2, 2))
    assert out.shape == (2, 2) and out.dtype == np.float32
    assert out[0, 0] == pytest.approx(0.01 * (0 + 1 + 4 + 5) / 4)
    assert fire.read_reflectance(path, (4, 4))[3, 3] == pytest.approx(0.15)


def test_the_reflective_band_is_a_sibling_the_ingest_copies():
    assert fire.REFLECTIVE_BAND in fire.BANDS and len(fire.BANDS) == 4
    seeder = Path(seed.__file__).read_text()
    for band in fire.BANDS:
        assert f'"**/*{band}_G19*"' in seeder  # the L1b association's include globs


# --------------------------------------------------------------------------- #
# the scoring harness (offline parts)
# --------------------------------------------------------------------------- #


def test_near_reaches_one_pixel_by_default():
    a = np.zeros((7, 7), dtype=bool)
    a[3, 3] = True
    assert score_fire.near(a).sum() == 9 and score_fire.near(a, 3).sum() == 49
    assert not score_fire.near(a)[3, 5]


def test_regimes_split_at_80_and_95_degrees():
    sza = np.array([10.0, 79.9, 80.0, 95.0, 95.1, np.nan], dtype="float32")
    assert score_fire.regime_of(sza).tolist() == [0, 0, 1, 1, 2, -1]


def test_compare_counts_matches_within_one_pixel_per_regime():
    fdc = np.full((10, 30), 100, dtype="int16")
    sza = np.repeat(np.array([30.0, 88.0, 130.0], dtype="float32"), 10)[None, :].repeat(10, 0)
    ours = np.zeros(fdc.shape, dtype=bool)
    fdc[2, 2], ours[3, 3] = 10, True  # day: high quality, found diagonally
    fdc[7, 7] = 13  # day: high quality, missed
    fdc[2, 12], ours[2, 14] = 15, True  # terminator: low probability; ours 2 px away
    ours[5, 25] = True  # night: nothing from NOAA anywhere near
    fdc[8, 25] = 150  # night: a surface NOAA does not test
    ours[8, 25] = True
    out = score_fire.compare(ours, fdc, sza)
    assert out["day"] == {
        "noaa_hq": 2, "noaa_hq_found": 1, "noaa_all": 2, "noaa_all_found": 1,
        "ours": 1, "ours_unmatched": 0, "ours_unmatched_far": 0, "ours_unmatched_noaa_clear": 0,
    }  # fmt: skip
    assert out["terminator"] == {
        "noaa_hq": 0, "noaa_hq_found": 0, "noaa_all": 1, "noaa_all_found": 0,
        "ours": 1, "ours_unmatched": 1, "ours_unmatched_far": 0, "ours_unmatched_noaa_clear": 1,
    }  # fmt: skip
    assert out["night"]["ours"] == 2 and out["night"]["ours_unmatched"] == 2
    assert out["night"]["ours_unmatched_far"] == 2
    assert out["night"]["ours_unmatched_noaa_clear"] == 1
    text = score_fire.report([{"start": "x", "regimes": out}])
    assert "50.0%" in text and text.splitlines()[-1].startswith("all")


def nodd_name(product, band, start):
    return f"{product}/2026/350/20/OR_{product}-M6{band}_G19_s{start}_e{start}_c{start}.nc"


def test_plan_picks_the_sampled_minutes_their_fdc_file_and_the_earlier_c07(monkeypatch, tmp_path):
    starts = ("20263501956180", "20263502001180", "20263502006180", "20263502021180")

    def listing(product, hour, cache):
        if product == "ABI-L2-FDCC":
            return {nodd_name(product, "", s): 5 for s in starts[1:] if hour.hour == 20}
        keys = {nodd_name(product, band, s): 10 for s in starts for band in ("C07", "C14", "C15")}
        keys.pop(nodd_name(product, "C15", starts[3]))  # 20:21 is incomplete on NODD
        return {k: v for k, v in keys.items() if f"_s2026350{hour:%H}" in k}

    monkeypatch.setattr(score_fire, "list_hour", listing)
    monkeypatch.setattr(score_fire, "SAMPLES", {"tune": (("2026-12-16T20", 1),)})
    scans = score_fire.plan("tune", tmp_path, ("C07", "C14", "C15"), history=2)
    assert [scan["start"] for scan in scans] == [starts[1]]
    keys = scans[0]["keys"]
    assert keys["FDC"] == nodd_name("ABI-L2-FDCC", "", starts[1])
    assert keys["C07-1"] == nodd_name("ABI-L1b-RadC", "C07", starts[0])  # the hour before
    assert "C07-2" not in keys
    assert sum(scans[0]["bytes"].values()) == 10 * 4 + 5


def test_the_harness_refuses_a_cache_inside_the_repository():
    inside = Path(score_fire.__file__).resolve().parents[1] / "cache"
    with pytest.raises(SystemExit, match="outside the repository"):
        score_fire.main(["--cache", str(inside), "--plan-only"])
    assert not inside.exists()


# --------------------------------------------------------------------------- #
# round 2: cold scenes
# --------------------------------------------------------------------------- #


def test_clear_reference_takes_the_warm_end_of_each_tile_and_borrows_from_neighbours():
    bt14 = np.full((100, 150), 250.0, "float32")
    bt14[:50, :50] = np.linspace(240.0, 260.0, 2500, dtype="float32").reshape(50, 50)
    bt14[50:, 100:] = 220.0  # a tile of cold cloud next to clear tiles
    valid = np.ones(bt14.shape, dtype=bool)
    valid[:50, 100:] = False  # a tile with no data
    ref = fire.clear_reference(bt14, valid, block=50)
    assert ref.shape == bt14.shape
    assert ref[0, 0] == pytest.approx(258.0, abs=0.1)  # 90th percentile of its tile
    assert ref[99, 149] == pytest.approx(250.0)  # the cloud tile borrows the clear one
    assert ref[0, 149] == pytest.approx(250.0)  # the empty tile too
    assert np.isnan(fire.clear_reference(bt14, np.zeros_like(valid), block=50)).all()


@pytest.mark.parametrize(
    ("clear", "w", "expected"),
    [
        (300.0, 0.0, 265.0),  # warm ground: never above CLOUD_BT14_K
        (270.0, 0.0, 250.0),  # cold ground at night: 20 K under it
        (240.0, 0.0, 230.0),  # never below COLDEST_CLOUD_TEST_K
        (270.0, 1.0, 265.0),  # by day: the fixed threshold
        (270.0, 0.5, 257.5),  # across the terminator: blended
        (np.nan, 0.0, 265.0),  # unknown ground
    ],
)
def test_the_cold_cloud_threshold_follows_the_ground_at_night_only(clear, w, expected):
    out = fire.cold_cloud_threshold(np.array([clear], "float32"), np.array([w], "float32"))
    assert out[0] == pytest.approx(expected)


@pytest.mark.parametrize(
    ("clear", "w", "expected"),
    [(300.0, 0.0, 285.0), (300.0, 1.0, 295.0), (260.0, 0.0, 275.0), (260.0, 1.0, 285.0),
     (np.nan, 0.0, 285.0)],
)  # fmt: skip
def test_the_3p9_um_minimum_drops_over_cold_ground_and_never_rises(clear, w, expected):
    out = fire.min_bt7(np.array([clear], "float32"), np.array([w], "float32"))
    assert out[0] == pytest.approx(expected)


@pytest.mark.parametrize(("sun", "found"), [(120.0, True), (60.0, False)])
def test_a_fire_on_cold_ground_is_found_at_night_and_not_thrown_away_as_cloud(sun, found):
    # a winter night at 255 K: every pixel is under the old fixed 265 K threshold
    bt7, bt14, bt15, sza = scene(surface_k=255.0, sun=sun)
    bt14[30, 30], bt7[30, 30] = 258.0, 285.0
    mask, table = fire.detect(bt7, bt14, bt15, sza)
    assert (fires(table) == [(30, 30)]) is found
    if found:
        assert (mask == fire.CLOUD).sum() == 0
    else:
        assert (mask == fire.CLOUD).all()  # by day the fixed threshold stands


# --------------------------------------------------------------------------- #
# round 2: known non-fire heat sources
# --------------------------------------------------------------------------- #


def small_grid():
    pytest.importorskip("pyproj")
    return {**GRID, "x_offset": -5.6e-05 * 10, "y_offset": 5.6e-05 * 10, "shape": (21, 21)}


def test_known_heat_mask_marks_the_source_pixel_and_its_neighbours():
    grid = small_grid()
    lon, lat = fire.lonlat(grid)
    mask = fire.known_heat_mask(grid, [(float(lon[4, 7]), float(lat[4, 7])), (0.0, 89.0)])
    assert mask.sum() == 9 and mask[3:6, 6:9].all()  # the pole is off this grid
    assert not fire.known_heat_mask(grid, []).any()
    assert fire.known_heat_mask(grid).shape == (21, 21)  # the committed table


def test_a_detection_at_a_known_heat_source_is_kept_flagged_not_counted_as_fire():
    bt7, bt14, bt15, sza = scene()
    bt7[20, 20] = bt7[40, 40] = 325.0
    known = np.zeros(bt7.shape, dtype=bool)
    known[19:22, 19:22] = True
    mask, table = fire.detect(bt7, bt14, bt15, sza, known_heat=known)
    assert fires(table) == [(20, 20), (40, 40)]
    assert table["persistent_hotspot"].tolist() == [True, False]
    assert table["confidence"].tolist() == ["high", "high"]  # the evidence is still reported
    assert mask[20, 20] == fire.KNOWN_HEAT and mask[40, 40] == fire.FIRE_HIGH
    _, table = fire.detect(bt7, bt14, bt15, sza)
    assert not table["persistent_hotspot"].any()


def test_the_committed_known_heat_table_is_lon_lat_pairs_on_the_conus_sector():
    for lon, lat in fire.KNOWN_HEAT_SOURCES:
        assert -152.0 <= lon <= -52.0 and 14.0 <= lat <= 57.0


def detections(start, *rows):
    return {"start": start, "detections": [[r, c, -100.0 - r, 30.0 + c, m] for r, c, m in rows]}


def test_known_heat_sources_need_many_scans_several_days_and_no_noaa_fire():
    day1 = [detections(f"2026001{n:07d}", (1, 1, False), (2, 2, False), (3, 3, False))
            for n in range(4)]  # fmt: skip
    day2 = [detections(f"2026002{n:07d}", (1, 1, False), (2, 2, True), (4, 4, False))
            for n in range(4)]  # fmt: skip
    # (1,1): 8 scans, 2 days, never matched -> in; (2,2): matched once -> out;
    # (3,3) and (4,4): one day each -> out
    assert score_fire.known_heat_sources(day1 + day2) == [(-101.0, 31.0)]
    assert score_fire.known_heat_sources(day1) == []


def test_write_known_heat_replaces_only_the_generated_block(tmp_path):
    module = tmp_path / "fire_copy.py"
    module.write_text(
        "A = 1\n# BEGIN KNOWN_HEAT_SOURCES\nKNOWN_HEAT_SOURCES = ()\n"
        "# END KNOWN_HEAT_SOURCES\nB = 2\n"
    )
    score_fire.write_known_heat(module, [(-115.25, 28.08)], "1 pixel from a test")
    text = module.read_text()
    scope: dict = {}
    exec(text, scope)
    assert scope["KNOWN_HEAT_SOURCES"] == ((-115.25, 28.08),)
    assert text.startswith("A = 1\n") and text.endswith("B = 2\n") and "# 1 pixel from" in text
    module.write_text("no block here\n")
    with pytest.raises(SystemExit, match="KNOWN_HEAT_SOURCES block"):
        score_fire.write_known_heat(module, [], "x")


def test_the_known_heat_table_is_never_built_from_the_hold_out(tmp_path):
    with pytest.raises(SystemExit, match="never the hold-out"):
        score_fire.main(["--cache", str(tmp_path), "--sample", "new-holdout", "--build-known-heat"])


def test_report_shows_the_known_heat_effect_as_its_own_table():
    fdc = np.full((5, 5), 100, dtype="int16")
    sza = np.full((5, 5), 30.0, "float32")
    ours = np.zeros((5, 5), dtype=bool)
    ours[2, 2] = True
    result = {
        "start": "x",
        "regimes": score_fire.compare(ours, fdc, sza),
        "regimes_without_known_heat": score_fire.compare(np.zeros_like(ours), fdc, sza),
    }
    text = score_fire.report([result])
    first, second = text.split("without detections at known non-fire heat sources")
    assert "1/1" in first and "1/1" not in second


def test_the_new_hold_out_days_are_spring_and_autumn_and_unused_for_tuning():
    days = {first[:10] for first, _ in score_fire.SAMPLES["new-holdout"]}
    assert days == {"2026-04-15", "2026-10-14"}
    assert not days & {first[:10] for first, _ in score_fire.SAMPLES["history"]}
