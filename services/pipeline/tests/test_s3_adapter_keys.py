"""#344: an S3 adapter never sends a leading slash as part of an object key.

A bucket-root ``source_path`` is written ``/``; SFTP/FTP read that as the real
root, but no S3 key starts with ``/``. Every method taking a path normalises
it, so the same association config works on all three protocols.
"""

from __future__ import annotations

import pytest

from pipeline.connections.adapters import S3Adapter
from pipeline.connections.adapters import s3 as s3_mod


class _Paginator:
    def __init__(self, client):
        self._client = client

    def paginate(self, **kwargs):
        self._client.calls.append(("list", kwargs["Prefix"]))
        return iter([{"Contents": [{"Key": "hrrr.1/a", "Size": 1}]}])


class _Client:
    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def get_paginator(self, name):
        return _Paginator(self)

    def download_fileobj(self, bucket, key, buffer, Config=None):
        self.calls.append(("get", key))

    def put_object(self, Bucket, Key, Body):
        self.calls.append(("put", Key))

    def delete_object(self, Bucket, Key):
        self.calls.append(("delete", Key))

    def copy_object(self, Bucket, Key, CopySource):
        self.calls.append(("copy", Key, CopySource["Key"]))

    def get_object(self, Bucket, Key):
        self.calls.append(("open", Key))
        return {"Body": object()}


@pytest.fixture
def adapter(monkeypatch):
    client = _Client()
    monkeypatch.setattr(s3_mod, "resolve_pinned", lambda host, allow_hosts=(): ["203.0.113.10"])
    monkeypatch.setattr(s3_mod.boto3, "client", lambda *a, **k: client)
    a = S3Adapter(
        {"bucket": "b", "endpoint": "http://minio:9000", "force_path_style": True},
        {"access_key_id": "x", "secret_access_key": "y"},
    )
    a.client = client  # type: ignore[attr-defined]
    return a


@pytest.mark.parametrize(
    ("given", "sent"),
    [("/", ""), ("/hrrr.20261214/conus/", "hrrr.20261214/conus/"), ("a/b/", "a/b/"), ("", "")],
)
async def test_list_drops_the_leading_slash(adapter, given, sent):
    await adapter.list(given)
    assert adapter.client.calls == [("list", sent)]


async def test_every_keyed_method_drops_the_leading_slash(adapter):
    await adapter.get("/k/get")
    await adapter.put("/k/put", b"x")
    await adapter.delete("/k/delete")
    await adapter.move("/k/src", "/k/dst")
    await adapter.copy_object_from("other", "/k/from", "/k/into")
    await adapter.open("/k/open")

    assert adapter.client.calls == [
        ("get", "k/get"),
        ("put", "k/put"),
        ("delete", "k/delete"),
        ("copy", "k/dst", "k/src"),
        ("delete", "k/src"),
        ("copy", "k/into", "/k/from"),
        ("open", "k/open"),
    ]
    assert adapter.copy_source("/k/x") == ("b", "k/x")
