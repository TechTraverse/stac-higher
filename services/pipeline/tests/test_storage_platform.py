"""storage.platform primitives pure over an injected S3-like client (M3-F: delete_key_batch)."""

from __future__ import annotations

import pytest


def test_delete_key_batch_is_quiet_and_maps_errors_per_key():
    from pipeline.storage.platform import delete_key_batch

    class Client:
        def __init__(self):
            self.calls = []

        def delete_objects(self, **kwargs):
            self.calls.append(kwargs)
            err = {"Key": "assets/c/i/bad.tif", "Code": "AccessDenied", "Message": "nope"}
            return {"Errors": [err]}

    client = Client()
    out = delete_key_batch(client, "bucket", ["assets/c/i/a.tif", "assets/c/i/bad.tif"])
    assert client.calls[0]["Bucket"] == "bucket"
    assert client.calls[0]["Delete"]["Quiet"] is True
    assert [o["Key"] for o in client.calls[0]["Delete"]["Objects"]] == [
        "assets/c/i/a.tif",
        "assets/c/i/bad.tif",
    ]
    assert out.deleted == ("assets/c/i/a.tif",)
    assert out.failed == {"assets/c/i/bad.tif": "AccessDenied: nope"}


def test_delete_key_batch_with_no_errors_deletes_everything():
    from pipeline.storage.platform import delete_key_batch

    class Client:
        def delete_objects(self, **kwargs):
            return {}

    out = delete_key_batch(Client(), "b", ["assets/c/i/a", "assets/c/i/b"])
    assert out.deleted == ("assets/c/i/a", "assets/c/i/b") and out.failed == {}


def test_delete_key_batch_refuses_more_than_the_api_limit_and_takes_empty_input():
    from pipeline.storage.platform import delete_key_batch

    with pytest.raises(ValueError):
        delete_key_batch(object(), "bucket", [f"assets/c/i/{n}" for n in range(1001)])
    assert delete_key_batch(object(), "bucket", []).deleted == ()
