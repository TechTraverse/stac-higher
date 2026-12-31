"""GROUP stage: none/shared_basename grouping + timeout handling."""

from __future__ import annotations

import datetime as dt

from _ingest_fake import EPOCH, FakeIngestRepo
from pipeline.delivery.config import CHECKSUMS
from pipeline.ingest.config import parse_ingest_config
from pipeline.ingest.group import SIDECAR_SUFFIXES, group_stage


async def _settle(repo, source_path, *, settled_at=EPOCH):
    repo.now = settled_at
    eid = await repo.insert_ledger_version(
        "assoc1", source_path, version=1, status="settled", size=10, fingerprint="fp"
    )
    return eid


async def test_none_rule_one_group_per_file():
    repo = FakeIngestRepo()
    await _settle(repo, "a.tif")
    await _settle(repo, "b.tif")
    cfg = parse_ingest_config({"source_path": "in", "grouping": {"rule": "none"}})
    result = await group_stage(repo, "assoc1", cfg, EPOCH)
    items = sorted(g.item_id for g in result.ready)
    assert items == ["a", "b"]
    assert all(len(g.members) == 1 for g in result.ready)


async def test_shared_basename_groups_siblings_after_timeout():
    repo = FakeIngestRepo()
    await _settle(repo, "scene.tif", settled_at=EPOCH)
    await _settle(repo, "scene.xml", settled_at=EPOCH)
    cfg = parse_ingest_config(
        {"source_path": "in", "grouping": {"rule": "shared_basename", "timeout_seconds": 120}}
    )
    # now is well past the timeout window
    now = EPOCH + dt.timedelta(seconds=600)
    result = await group_stage(repo, "assoc1", cfg, now)
    assert len(result.ready) == 1
    group = result.ready[0]
    assert group.item_id == "scene"
    assert sorted(m.source_path for m in group.members) == ["scene.tif", "scene.xml"]


async def test_shared_basename_waits_within_window():
    repo = FakeIngestRepo()
    await _settle(repo, "scene.tif", settled_at=EPOCH)
    cfg = parse_ingest_config(
        {"source_path": "in", "grouping": {"rule": "shared_basename", "timeout_seconds": 300}}
    )
    now = EPOCH + dt.timedelta(seconds=100)  # inside the window
    result = await group_stage(repo, "assoc1", cfg, now)
    assert result.ready == []
    assert result.waiting == 1


async def test_shared_basename_discard_on_timeout_marks_failed():
    repo = FakeIngestRepo()
    eid = await _settle(repo, "scene.tif", settled_at=EPOCH)
    cfg = parse_ingest_config(
        {
            "source_path": "in",
            "grouping": {
                "rule": "shared_basename",
                "timeout_seconds": 60,
                "on_timeout": "discard",
            },
        }
    )
    now = EPOCH + dt.timedelta(seconds=600)
    result = await group_stage(repo, "assoc1", cfg, now)
    assert result.ready == []
    assert result.discarded == 1
    assert repo.rows[eid].status == "failed"


async def test_reference_mode_forms_groups_like_copy():
    repo = FakeIngestRepo()
    await _settle(repo, "a.tif")
    cfg = parse_ingest_config({"source_path": "in", "storage_mode": "reference"})
    result = await group_stage(repo, "assoc1", cfg, EPOCH)
    assert len(result.ready) == 1
    assert result.ready[0].item_id == "a"


# --- X-7 (#45): sidecars that append to the primary's full filename ---------

LATE = EPOCH + dt.timedelta(seconds=600)


def _shared(timeout_seconds: int = 60, on_timeout: str = "ingest_partial"):
    return parse_ingest_config(
        {
            "source_path": "in",
            "grouping": {
                "rule": "shared_basename",
                "timeout_seconds": timeout_seconds,
                "on_timeout": on_timeout,
            },
        }
    )


def _groups(result) -> dict[str, list[str]]:
    """item id -> member source paths, in the order GROUP emitted them."""
    return {g.item_id: [m.source_path for m in g.members] for g in result.ready}


async def test_shared_basename_pairs_a_file_with_its_appended_sidecar():
    repo = FakeIngestRepo()
    for path in ("x.grib2", "x.grib2.idx", "y.grib2.idx"):
        await _settle(repo, path)
    result = await group_stage(repo, "assoc1", _shared(), LATE)
    assert _groups(result) == {
        "x": ["x.grib2", "x.grib2.idx"],
        # an orphan sidecar keeps the id it had before sidecars were known
        "y.grib2": ["y.grib2.idx"],
    }


async def test_shared_basename_groups_the_hrrr_pair_under_the_grib2_stem():
    repo = FakeIngestRepo()
    prefix = "hrrr.20260922/conus/"
    await _settle(repo, prefix + "hrrr.t04z.wrfsfcf00.grib2.idx", settled_at=EPOCH)
    await _settle(
        repo, prefix + "hrrr.t04z.wrfsfcf00.grib2", settled_at=EPOCH + dt.timedelta(seconds=5)
    )
    result = await group_stage(repo, "assoc1", _shared(), LATE)
    assert _groups(result) == {
        "hrrr.t04z.wrfsfcf00": [
            prefix + "hrrr.t04z.wrfsfcf00.grib2",  # primary first, though it settled second
            prefix + "hrrr.t04z.wrfsfcf00.grib2.idx",
        ]
    }


async def test_a_sidecar_and_its_late_primary_share_one_collection_window():
    repo = FakeIngestRepo()
    await _settle(repo, "x.grib2.idx", settled_at=EPOCH)
    await _settle(repo, "x.grib2", settled_at=EPOCH + dt.timedelta(seconds=50))
    cfg = _shared(timeout_seconds=120)
    pending = await group_stage(repo, "assoc1", cfg, EPOCH + dt.timedelta(seconds=100))
    assert (pending.ready, pending.waiting) == ([], 1)  # one product waiting, not two
    # the window runs from the earliest member (the sidecar, at EPOCH)
    result = await group_stage(repo, "assoc1", cfg, EPOCH + dt.timedelta(seconds=130))
    assert _groups(result) == {"x": ["x.grib2", "x.grib2.idx"]}


async def test_gdal_aux_xml_joins_its_raster_beside_a_plain_sidecar():
    repo = FakeIngestRepo()
    for path in ("scene.tif", "scene.tif.aux.xml", "scene.xml"):
        await _settle(repo, path)
    result = await group_stage(repo, "assoc1", _shared(), LATE)
    # non-sidecar members keep their settled order; appended sidecars follow
    assert _groups(result) == {"scene": ["scene.tif", "scene.xml", "scene.tif.aux.xml"]}


async def test_sidecar_suffixes_match_case_insensitively():
    repo = FakeIngestRepo()
    await _settle(repo, "SCENE.TIF")
    await _settle(repo, "SCENE.TIF.AUX.XML")
    result = await group_stage(repo, "assoc1", _shared(), LATE)
    assert _groups(result) == {"SCENE": ["SCENE.TIF", "SCENE.TIF.AUX.XML"]}


async def test_a_primary_whose_own_name_ends_in_a_sidecar_suffix():
    repo = FakeIngestRepo()
    await _settle(repo, "catalog.idx")  # a primary: no file named `catalog` beside it
    await _settle(repo, "catalog.idx.sha256")  # ...with its own checksum sidecar
    await _settle(repo, "run.v2.idx")  # blind stripping would make this stem `run`
    await _settle(repo, "run.tif")
    result = await group_stage(repo, "assoc1", _shared(), LATE)
    assert _groups(result) == {
        "catalog": ["catalog.idx", "catalog.idx.sha256"],
        "run.v2": ["run.v2.idx"],  # not pulled into `run`: there is no file named `run.v2`
        "run": ["run.tif"],
    }


async def test_a_delivered_product_with_a_dotted_item_id_stays_one_group():
    """What delivery writes beside an item (delivery/payload.py): a checksum
    per asset file (`{filename}.sha256`), `{item_id}.json`, `{item_id}.done`."""
    repo = FakeIngestRepo()
    stem = "out/hrrr.t04z.wrfsfcf00"
    names = [
        f"{stem}.grib2",
        f"{stem}.grib2.idx",
        f"{stem}.grib2.sha256",
        f"{stem}.grib2.idx.sha256",
        f"{stem}.json",
        f"{stem}.done",
    ]
    for path in names:
        await _settle(repo, path)
    result = await group_stage(repo, "assoc1", _shared(), LATE)
    assert len(result.ready) == 1
    group = result.ready[0]
    assert group.item_id == "hrrr.t04z.wrfsfcf00"
    assert sorted(m.source_path for m in group.members) == sorted(names)


async def test_a_sidecar_pairs_only_within_its_own_directory():
    repo = FakeIngestRepo()
    await _settle(repo, "a/x.grib2")
    await _settle(repo, "b/x.grib2.idx")
    result = await group_stage(repo, "assoc1", _shared(), LATE)
    assert _groups(result) == {"x": ["a/x.grib2"], "x.grib2": ["b/x.grib2.idx"]}


async def test_groups_without_appended_sidecars_keep_their_member_order():
    repo = FakeIngestRepo()
    await _settle(repo, "x.xml", settled_at=EPOCH)
    await _settle(repo, "x.nc", settled_at=EPOCH + dt.timedelta(seconds=5))
    result = await group_stage(repo, "assoc1", _shared(), LATE)
    assert _groups(result) == {"x": ["x.xml", "x.nc"]}  # same grouping, id and order as before


async def test_none_rule_is_not_sidecar_aware():
    repo = FakeIngestRepo()
    await _settle(repo, "x.grib2")
    await _settle(repo, "x.grib2.idx")
    cfg = parse_ingest_config({"source_path": "in", "grouping": {"rule": "none"}})
    result = await group_stage(repo, "assoc1", cfg, EPOCH)
    assert _groups(result) == {"x": ["x.grib2"], "x.grib2": ["x.grib2.idx"]}


async def test_discard_drops_a_paired_product_as_one_group():
    repo = FakeIngestRepo()
    grib = await _settle(repo, "x.grib2")
    idx = await _settle(repo, "x.grib2.idx")
    result = await group_stage(repo, "assoc1", _shared(on_timeout="discard"), LATE)
    assert (result.ready, result.discarded) == ([], 1)
    assert repo.rows[grib].status == repo.rows[idx].status == "failed"


def test_sidecar_suffixes_cover_delivery_checksums_and_are_unambiguous():
    assert {f".{algo}" for algo in CHECKSUMS} <= set(SIDECAR_SUFFIXES)
    assert ".done" not in SIDECAR_SUFFIXES  # `{item_id}.done` already shares the item stem
    for suffix in SIDECAR_SUFFIXES:
        assert suffix.startswith(".") and suffix == suffix.lower()
        assert not any(other != suffix and suffix.endswith(other) for other in SIDECAR_SUFFIXES)


# --- #323: grouping.item_id = "path" -------------------------------------

HRRR_D1 = "hrrr.20261214/conus/hrrr.t12z.wrfsfcf00.grib2"
HRRR_D2 = "hrrr.20261215/conus/hrrr.t12z.wrfsfcf00.grib2"


def _cfg(rule, item_id=None):
    grouping = {"rule": rule, "timeout_seconds": 0}
    if item_id is not None:
        grouping["item_id"] = item_id
    return parse_ingest_config({"source_path": "in", "grouping": grouping})


async def _ids(rule, item_id, paths):
    repo = FakeIngestRepo()
    for p in paths:
        await _settle(repo, p)
    result = await group_stage(repo, "assoc1", _cfg(rule, item_id), EPOCH)
    return sorted(g.item_id for g in result.ready)


def test_item_id_defaults_to_stem_and_rejects_unknown():
    import pytest

    from pipeline.ingest.config import IngestConfigError

    assert parse_ingest_config({"source_path": "in"}).grouping.item_id == "stem"
    assert _cfg("none", "path").grouping.item_id == "path"
    with pytest.raises(IngestConfigError):
        _cfg("none", "nope")


async def test_path_ids_distinguish_days_rule_none():
    ids = await _ids("none", "path", [HRRR_D1, HRRR_D2])
    assert ids == [
        "hrrr.20261214_conus_hrrr.t12z.wrfsfcf00",
        "hrrr.20261215_conus_hrrr.t12z.wrfsfcf00",
    ]


async def test_path_ids_distinguish_days_shared_basename_with_idx():
    paths = [HRRR_D1, HRRR_D1 + ".idx", HRRR_D2, HRRR_D2 + ".idx"]
    ids = await _ids("shared_basename", "path", paths)
    assert ids == [
        "hrrr.20261214_conus_hrrr.t12z.wrfsfcf00",
        "hrrr.20261215_conus_hrrr.t12z.wrfsfcf00",
    ]


async def test_stem_and_absent_key_keep_colliding_ids():
    for item_id in ("stem", None):
        for rule in ("none", "shared_basename"):
            ids = await _ids(rule, item_id, [HRRR_D1, HRRR_D2])
            assert ids == ["hrrr.t12z.wrfsfcf00"] * 2


async def test_path_id_for_top_level_file_equals_stem():
    assert await _ids("none", "path", ["a.tif"]) == ["a"]
    assert await _ids("shared_basename", "path", ["a.tif", "a.xml"]) == ["a"]


async def test_path_id_strips_leading_markers():
    assert await _ids("none", "path", ["./d1/a.tif"]) == ["d1_a"]
    assert await _ids("none", "path", ["/d1/a.tif"]) == ["d1_a"]


async def test_path_id_never_empty():
    assert await _ids("none", "path", ["/.."]) == ["item"]
