"""The NOAA product worked examples (pipeline.demo.noaa_products, GitHub #352).

Covers the pure parts: the gridding maths, and — the reason the examples
exist — how a run finds sibling bands, the previous scan and a window's files
by listing its source collection's prefix. The fire detection rules are in
test_noaa_fire.py.
"""

from __future__ import annotations

import datetime as dt

import numpy as np
import pytest

from pipeline.demo import noaa_products
from pipeline.demo.noaa_products import fire, glm_grid, seed

ROOT = "assets/goes19-abi-l1b-radc/"


class FakeS3:
    """Just enough of boto3's list_objects_v2 paginator."""

    def __init__(self, keys):
        self.keys = sorted(keys)

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def paginate(self, *, Bucket, Prefix):
        return [{"Contents": [{"Key": k} for k in self.keys if k.startswith(Prefix)]}]


def l1b_key(band, start):
    stem = f"OR_ABI-L1b-RadC-M6{band}_G19_s{start}_e{start}_c{start}"
    return f"{ROOT}{stem}/{stem}.nc"


def test_scan_name_and_time():
    m = fire.NAME.search(l1b_key("C07", "20263522001182"))
    assert (m["scene"], m["mode"], m["band"], m["sat"]) == ("C", "6", "C07", "G19")
    assert fire.scan_time(m["start"]) == dt.datetime(2026, 12, 18, 20, 1, 18, 200000, tzinfo=dt.UTC)


def test_find_scan_returns_only_the_bands_already_stored():
    s3 = FakeS3([l1b_key("C07", "20263522001182"), l1b_key("C14", "20263522001182"),
                 l1b_key("C15", "20263521956182")])  # fmt: skip
    m = fire.NAME.search(l1b_key("C07", "20263522001182"))
    found = fire.find_scan(s3, "bucket", ROOT, m, "20263522001182")
    assert sorted(found) == ["C07", "C14"]  # C15 of this scan has not landed
    assert found["C14"] == l1b_key("C14", "20263522001182")


def test_previous_c07_is_the_latest_earlier_scan_across_the_hour_boundary():
    s3 = FakeS3([l1b_key("C07", t) for t in ("20263521951182", "20263521956182")]
                + [l1b_key("C07", "20263522001182"), l1b_key("C14", "20263521956182")])  # fmt: skip
    m = fire.NAME.search(l1b_key("C07", "20263522001182"))
    token, key = fire.previous_c07(s3, "bucket", ROOT, m, "20263522001182")
    assert token == "20263521956182"
    assert key == l1b_key("C07", "20263521956182")
    assert fire.previous_c07(FakeS3([]), "bucket", ROOT, m, "20263522001182") is None


def test_window_of_floors_to_five_minutes():
    when = dt.datetime(2026, 12, 18, 22, 9, 40, tzinfo=dt.UTC)
    begin, end = glm_grid.window_of(when)
    assert (begin.minute, end.minute, begin.second) == (5, 10, 0)


def lcfa(n_flashes=1):
    ids = np.arange(n_flashes)
    return {
        "event_lat": np.zeros(n_flashes), "event_lon": np.full(n_flashes, -75.0),
        "event_energy": np.full(n_flashes, 1e-15), "event_parent_group_id": ids,
        "group_id": ids, "group_parent_flash_id": ids, "flash_id": ids,
        "flash_lat": np.zeros(n_flashes), "flash_lon": np.full(n_flashes, -75.0),
        "flash_energy": np.full(n_flashes, 1e-15), "flash_area": np.full(n_flashes, 64e6),
        "flash_quality_flag": np.zeros(n_flashes),
        "flash_time_offset_of_first_event": np.zeros(n_flashes),
        "flash_time_offset_of_last_event": np.zeros(n_flashes),
        "time_coverage_start": "2026-12-18T22:05:00Z",
    }  # fmt: skip


def test_merge_keeps_ids_from_different_files_apart():
    merged = glm_grid.merge([lcfa(2), lcfa(2), {**lcfa(0), "event_lat": np.array([])}])
    assert merged["flash_id"].size == 4
    assert np.unique(merged["flash_id"]).size == 4
    assert set(merged["event_parent_group_id"]) == set(merged["group_id"])


def test_grid_counts_each_flash_once_per_cell():
    pytest.importorskip("pyproj")
    # two flashes at the sub-satellite point, in two files
    fed, toe, mfa = glm_grid.grid(glm_grid.merge([lcfa(1), lcfa(1)]), "G19")
    lit = fed > 0
    assert lit.sum() == glm_grid.STAMP**2
    assert (fed[lit] == 2.0).all()
    assert toe.sum() == pytest.approx(2.0)  # 2 x 1 fJ, spread over the stamp
    assert np.nanmin(mfa) == pytest.approx(64.0)


def test_code_substitutes_tokens_and_refuses_a_missing_one():
    source = noaa_products.code("fire.py", output_collection="x-fire")
    assert 'OUTPUT_COLLECTION = "x-fire"' in source
    with pytest.raises(ValueError, match="__MODE__"):
        noaa_products.code("fire.py", mode="5min")


def test_every_seeded_process_compiles_and_wires_to_known_collections():
    assert len({ids for pair in seed.IDS.values() for ids in pair}) == 2 * len(seed.IDS)
    for key, name, kind, _d, runtime, script, sources, outputs in seed.PROCESSES:
        text = (
            seed.l1b_extractor_code()
            if script is None
            else noaa_products.code(*script[:1], **script[1])
        )
        compile(text, name, "exec")
        assert "__" + "OUTPUT_COLLECTION" + "__" not in text
        assert key in seed.IDS and runtime["network"]["level"] == "isolated"
        assert set(sources) | set(outputs) <= set(seed.COLLECTIONS)
        assert (kind == "extractor") == (not sources and not outputs)
    assert '"Rad"' in seed.l1b_extractor_code()
