"""The input planner (GOES spec §3): pure, no I/O."""

from __future__ import annotations

import copy
import json
from dataclasses import asdict
from pathlib import Path

import pytest

from pipeline.process.inputs import (
    InputPlanError,
    input_env,
    parse_canonical_href,
    plan_inputs,
    source_location,
)

FIXTURES = Path(__file__).resolve().parents[3] / "tests" / "contract-fixtures"
FIXTURE = json.loads((FIXTURES / "process-input-manifest.json").read_text())
EXTRACT_FIXTURE = json.loads((FIXTURES / "process-extract-manifest.json").read_text())


def _documents(given):
    return {tuple(k.split("/", 1)): v for k, v in given["documents"].items()}


def _source_hrefs(given):
    """`{collection}/{item_id}` → `{filename: source href}`, as the ledger
    reports it for reference-mode assets."""
    return {tuple(k.split("/", 1)): v for k, v in given.get("source_hrefs", {}).items()}


def _sources(given):
    """`{collection}/{item_id}` → `{filename: source location}` (#322)."""
    return {tuple(k.split("/", 1)): v for k, v in given.get("sources", {}).items()}


def _at(fixture, path: str):
    """Walk a fixture `$ref` path (`given.documents.<key>`, `given.refs.0.draft`):
    dotted segments, integers indexing lists. Document keys hold a `/` but never
    a `.`, so a plain split is unambiguous."""
    node = fixture
    for seg in path.split("."):
        node = node[int(seg)] if isinstance(node, list) else node[seg]
    return node


def _resolve_refs(expected_manifest, fixture):
    out = copy.deepcopy(expected_manifest)
    for entry in out["items"]:
        entry["item"] = _at(fixture, entry["item"]["$ref"])
    return out


def test_plan_matches_the_golden_fixture():
    given, expected = FIXTURE["given"], FIXTURE["expected"]
    plan = plan_inputs(
        run_id=given["run_id"],
        process_id=given["process_id"],
        batch_id=given["batch_id"],
        kind="transform",
        refs=given["refs"],
        documents=_documents(given),
        source_collections=given["source_collections"],
        bucket=given["bucket"],
        asset_href_base=given["asset_href_base"],
    )
    assert plan.manifest_key == expected["manifest_key"]
    assert list(plan.read_prefixes) == expected["read_prefixes"]
    assert [asdict(f) for f in plan.fetches] == expected["fetches"]
    assert plan.manifest == _resolve_refs(expected["manifest"], FIXTURE)


def test_extract_plan_matches_the_golden_fixture():
    given, expected = EXTRACT_FIXTURE["given"], EXTRACT_FIXTURE["expected"]
    plan = plan_inputs(
        run_id=given["run_id"],
        process_id=given["process_id"],
        batch_id=given["batch_id"],
        kind="extract",
        refs=given["refs"],
        documents=_documents(given),
        source_collections=given["source_collections"],
        bucket=given["bucket"],
        asset_href_base=given["asset_href_base"],
        source_hrefs=_source_hrefs(given),
        sources=_sources(given),
    )
    assert plan.manifest_key == expected["manifest_key"]
    assert list(plan.read_prefixes) == expected["read_prefixes"]
    assert [asdict(f) for f in plan.fetches] == expected["fetches"]
    assert plan.manifest == _resolve_refs(expected["manifest"], EXTRACT_FIXTURE)


def _hrrr_plan(**kwargs):
    draft = {
        "id": "hrrr.t12z.wrfsfcf00",
        "assets": {
            "hrrr.t12z.wrfsfcf00": {
                "href": "/api/assets/hrrr/hrrr.t12z.wrfsfcf00/hrrr.t12z.wrfsfcf00.grib2"
            },
            "hrrr.t12z.wrfsfcf00.grib2": {
                "href": "/api/assets/hrrr/hrrr.t12z.wrfsfcf00/hrrr.t12z.wrfsfcf00.grib2.idx"
            },
        },
    }
    plan = plan_inputs(
        run_id="r",
        process_id="p",
        batch_id="b",
        kind="extract",
        refs=[{"item_id": "hrrr.t12z.wrfsfcf00", "collection_id": "hrrr", "draft": draft}],
        documents={},
        source_collections=["hrrr"],
        bucket="bkt",
        asset_href_base="/api/assets",
        **kwargs,
    )
    return plan, plan.manifest["items"][0]["assets"]


def test_a_copied_file_carries_its_source_path_and_reads_in_place():
    """#322: a copy-mode draft's hrefs are canonical, so the source directory
    (the HRRR cycle date) reaches the run only as `source`. It changes
    nothing else: the bytes are still read in place, nothing is fetched."""
    key = ("hrrr", "hrrr.t12z.wrfsfcf00")
    plan, assets = _hrrr_plan(
        sources={
            key: {
                "hrrr.t12z.wrfsfcf00.grib2": "/hrrr.20261213/conus/hrrr.t12z.wrfsfcf00.grib2",
                "hrrr.t12z.wrfsfcf00.grib2.idx": (
                    "/hrrr.20261213/conus/hrrr.t12z.wrfsfcf00.grib2.idx"
                ),
            }
        }
    )
    assert plan.fetches == ()
    grib = assets["hrrr.t12z.wrfsfcf00"]
    assert grib["source"] == "/hrrr.20261213/conus/hrrr.t12z.wrfsfcf00.grib2"
    assert grib["staged"] is False
    assert grib["key"] == "assets/hrrr/hrrr.t12z.wrfsfcf00/hrrr.t12z.wrfsfcf00.grib2"
    assert assets["hrrr.t12z.wrfsfcf00.grib2"]["source"].endswith(".grib2.idx")


def test_a_reference_file_falls_back_to_its_source_href():
    """A reference-mode asset is located even if only `source_hrefs` knows it."""
    key = ("hrrr", "hrrr.t12z.wrfsfcf00")
    url = "https://noaa-hrrr-bdp-pds.s3.amazonaws.com/hrrr.20261213/conus/hrrr.t12z.wrfsfcf00.grib2"
    _, assets = _hrrr_plan(source_hrefs={key: {"hrrr.t12z.wrfsfcf00.grib2": url}})
    assert assets["hrrr.t12z.wrfsfcf00"]["source"] == url
    assert assets["hrrr.t12z.wrfsfcf00"]["staged"] is True


def test_a_file_the_ledger_does_not_know_has_no_source_key():
    _, assets = _hrrr_plan()
    assert all("source" not in a for a in assets.values())


@pytest.mark.parametrize(
    "source_href,base,relpath,expected",
    [
        ("https://b.s3.amazonaws.com/a/x.tif", "a/", "x.tif", "https://b.s3.amazonaws.com/a/x.tif"),
        (None, "hrrr.20261213/conus/", "hrrr.t12z.wrfsfcf00.grib2",
         "/hrrr.20261213/conus/hrrr.t12z.wrfsfcf00.grib2"),
        (None, "va", "2021/60cm/m.tif", "/va/2021/60cm/m.tif"),
        (None, "", "va/2021/m.tif", "/va/2021/m.tif"),
        (None, None, "x.tif", "/x.tif"),
        (None, "/incoming/", "x.tif", "/incoming/x.tif"),
    ],
)
def test_source_location(source_href, base, relpath, expected):
    assert source_location(source_href, base, relpath) == expected


def test_a_draft_ref_needs_no_pgstac_document():
    """An extractor's item is not catalogued yet — the ref carries it, so a
    missing pgstac document must not skip the item."""
    plan = plan_inputs(
        run_id="r",
        process_id="p",
        batch_id="b",
        kind="extract",
        refs=[{"item_id": "i", "collection_id": "c", "draft": {"id": "i", "assets": {}}}],
        documents={},
        source_collections=["c"],
        bucket="b",
        asset_href_base="/api/assets",
    )
    assert plan.manifest["items"][0]["item"] == {"id": "i", "assets": {}}
    assert "skipped" not in plan.manifest


@pytest.mark.parametrize(
    "href,parsed",
    [
        ("/api/assets/c/i/f.tif", ("c", "i", "f.tif")),
        ("/api/assets/c/i/f%20g.tif", ("c", "i", "f g.tif")),
        ("https://x/y.tif", None),
        ("/api/assets/c/i", None),
        ("/api/assets/c/../f", None),
        (None, None),
    ],
)
def test_parse_canonical_href(href, parsed):
    assert parse_canonical_href(href) == parsed


def test_legacy_ref_without_collection_uses_the_single_source_collection():
    doc = {"id": "i", "collection": "only", "assets": {}}
    plan = plan_inputs(
        run_id=FIXTURE["given"]["run_id"],
        process_id="p",
        batch_id="b",
        kind="transform",
        refs=[{"item_id": "i"}],
        documents={("only", "i"): doc},
        source_collections=["only"],
        bucket="b",
        asset_href_base="/api/assets",
    )
    assert plan.manifest["items"][0]["collection"] == "only"
    assert plan.manifest["items"][0]["op"] == "unknown"


def test_legacy_ref_is_ambiguous_with_two_source_collections():
    with pytest.raises(InputPlanError, match="collection"):
        plan_inputs(
            run_id=FIXTURE["given"]["run_id"],
            process_id="p",
            batch_id="b",
            kind="transform",
            refs=[{"item_id": "i"}],
            documents={},
            source_collections=["a", "b"],
            bucket="b",
            asset_href_base="/api/assets",
        )


def test_asset_without_a_usable_href_is_omitted_from_assets_but_item_kept():
    doc = {
        "id": "i",
        "collection": "c",
        "assets": {"odd": {"title": "no href"}, "rel": {"href": "a/b.tif"}},
    }
    plan = plan_inputs(
        run_id=FIXTURE["given"]["run_id"],
        process_id="p",
        batch_id="b",
        kind="transform",
        refs=[{"item_id": "i", "collection_id": "c", "op": "insert"}],
        documents={("c", "i"): doc},
        source_collections=["c"],
        bucket="b",
        asset_href_base="/api/assets",
    )
    assert plan.manifest["items"][0]["assets"] == {}
    assert plan.fetches == ()


def test_input_env_names_prefix_and_manifest():
    env = input_env(FIXTURE["given"]["run_id"], "staging/runs/x/inputs/b/manifest.json")
    assert env == {
        "STAC_HIGHER_INPUT_PREFIX": f"staging/runs/{FIXTURE['given']['run_id']}/inputs/",
        "STAC_HIGHER_INPUT_MANIFEST": "staging/runs/x/inputs/b/manifest.json",
    }


def test_reference_mode_canonical_href_is_staged_from_its_source():
    doc = {
        "id": "i", "collection": "c",
        "assets": {"scene": {"href": "/api/assets/c/i/scene.nc"}},
    }
    plan = plan_inputs(
        run_id="r", process_id="p", batch_id="b", kind="transform",
        refs=[{"item_id": "i", "collection_id": "c"}],
        documents={("c", "i"): doc}, source_collections=["c"],
        bucket="stac-higher", asset_href_base="/api/assets",
        source_hrefs={("c", "i"): {"scene.nc": "https://src.example/x/scene.nc"}},
    )
    (fetch,) = plan.fetches
    assert fetch.href == "https://src.example/x/scene.nc"
    assert fetch.key == "staging/runs/r/inputs/b/i/scene.nc"
    asset = plan.manifest["items"][0]["assets"]["scene"]
    assert asset["staged"] is True and asset["key"] == fetch.key
    # The manifest keeps the CATALOG href for provenance, not the source URL.
    assert asset["href"] == "/api/assets/c/i/scene.nc"
    # Still granted: the collection prefix (a copy-mode sibling may need it).
    assert list(plan.read_prefixes) == ["assets/c/"]


def test_canonical_href_without_a_source_href_stays_platform_held():
    doc = {"id": "i", "collection": "c", "assets": {"a": {"href": "/api/assets/c/i/a.tif"}}}
    plan = plan_inputs(
        run_id="r", process_id="p", batch_id="b", kind="transform",
        refs=[{"item_id": "i", "collection_id": "c"}], documents={("c", "i"): doc},
        source_collections=["c"], bucket="stac-higher", asset_href_base="/api/assets",
        source_hrefs={("c", "i"): {"other.tif": "https://src.example/other.tif"}},
    )
    assert plan.fetches == ()
    assert plan.manifest["items"][0]["assets"]["a"]["key"] == "assets/c/i/a.tif"
