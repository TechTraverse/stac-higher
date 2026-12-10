"""Canonical asset key builder + platform put_object primitive."""

from __future__ import annotations

import pytest

from pipeline.storage import platform
from pipeline.storage.keys import InvalidKeySegment, asset_href, canonical_asset_key


def test_canonical_asset_key_layout():
    assert (
        canonical_asset_key("sentinel-2", "S2A_2026", "scene.tif")
        == "assets/sentinel-2/S2A_2026/scene.tif"
    )


@pytest.mark.parametrize("bad", ["", ".", "..", "a/b", "a\\b"])
def test_canonical_asset_key_rejects_traversal(bad):
    with pytest.raises(InvalidKeySegment):
        canonical_asset_key(bad, "item", "f.tif")
    with pytest.raises(InvalidKeySegment):
        canonical_asset_key("coll", bad, "f.tif")
    with pytest.raises(InvalidKeySegment):
        canonical_asset_key("coll", "item", bad)


def test_canonical_asset_key_refuses_the_cube_repository_item_id():
    # Z-2 (ADR 0022): assets/{c}/_cube/ is a cube repository's prefix, so no
    # item may write bytes under it. The app's SAFE_SEGMENT already refuses
    # a leading `_`; this keeps the pipeline from disagreeing.
    with pytest.raises(InvalidKeySegment):
        canonical_asset_key("goes19-c13-cube", "_cube", "f.nc")
    # Only as an item id: a filename or collection named `_cube` is not the
    # repository prefix.
    assert canonical_asset_key("c", "item", "_cube") == "assets/c/item/_cube"


class _CaptureS3:
    def __init__(self):
        self.calls = []

    def put_object(self, **kwargs):
        self.calls.append(kwargs)


def test_put_object_passes_bytes_and_key():
    client = _CaptureS3()
    platform.put_object(client, "bucket", "assets/c/i/f.tif", b"xyz")
    assert client.calls == [{"Bucket": "bucket", "Key": "assets/c/i/f.tif", "Body": b"xyz"}]


def test_put_object_sets_content_type_when_given():
    client = _CaptureS3()
    platform.put_object(client, "b", "k", b"1", content_type="image/tiff")
    assert client.calls[0]["ContentType"] == "image/tiff"


def test_asset_href_is_root_relative_and_encoded():
    assert (
        asset_href("col lection", "item/id", "a b.tif")
        == "/api/assets/col%20lection/item%2Fid/a%20b.tif"
    )


def test_asset_href_respects_custom_base():
    assert asset_href("c", "i", "f.tif", base="/assets") == "/assets/c/i/f.tif"


def test_item_asset_prefix_is_the_canonical_item_prefix():
    from pipeline.storage.keys import item_asset_prefix

    assert item_asset_prefix("sentinel-2", "item-1") == "assets/sentinel-2/item-1/"


def test_key_within_collection_guards_the_bulk_delete():
    from pipeline.storage.keys import key_within_collection

    assert key_within_collection("assets/sentinel-2/item-1/B02.tif", "sentinel-2")
    assert key_within_collection("assets/sentinel-2/", "sentinel-2")
    assert not key_within_collection("assets/sentinel-2x/item-1/B02.tif", "sentinel-2")
    assert not key_within_collection("assets/other/item-1/B02.tif", "sentinel-2")
    assert not key_within_collection("staging/sentinel-2/item-1/B02.tif", "sentinel-2")
    assert not key_within_collection("", "sentinel-2")
    assert not key_within_collection("assets//item-1/B02.tif", "")
