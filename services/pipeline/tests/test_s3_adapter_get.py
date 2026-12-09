"""#76: ``S3Adapter.get`` survives a source that stalls mid-download.

NOAA's NODD bucket regularly goes quiet partway through a GOES granule. The
adapter used to read the body in one go, outside botocore's retries, so one
stall raised ``ReadTimeoutError`` and failed the whole process run. These
tests drive the real adapter (real boto3 client, real egress check with the
fake server allow-listed) against :class:`FakeNodd`, which can stall a
download, and shorten the client's read timeout so a stall costs a second.
"""

from __future__ import annotations

import os

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError

from _fake_nodd import BUCKET, FakeNodd
from pipeline.connections.adapters import s3 as s3_mod
from pipeline.connections.adapters.s3 import S3Adapter
from pipeline.process.inputs import InputPlan, RemoteFetch
from pipeline.process.staging import InputStagingError, stage_inputs

MB = 1024 * 1024


@pytest.fixture
def nodd(tmp_path, monkeypatch):
    # A stall must outlast the read timeout, and a normal answer must not.
    monkeypatch.setattr(s3_mod, "READ_TIMEOUT_SECONDS", 0.5)
    server = FakeNodd(tmp_path / "bucket")
    server.stall_seconds = 1.5
    yield server
    server.close()


def _adapter(nodd: FakeNodd, *, anonymous: bool = True) -> S3Adapter:
    return S3Adapter(
        {
            "bucket": BUCKET,
            "region": "us-east-1",
            "endpoint": nodd.endpoint,
            "force_path_style": True,
            "anonymous": anonymous,
        },
        {} if anonymous else {"access_key_id": "x", "secret_access_key": "y"},
        allow_hosts=frozenset({"127.0.0.1"}),
    )


def _put(nodd: FakeNodd, key: str, size: int) -> bytes:
    data = os.urandom(size)
    path = nodd.root / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return data


def _gets(nodd: FakeNodd, key: str) -> list[dict[str, str]]:
    return [headers for method, k, headers in nodd.requests if method == "GET" and k == key]


async def test_an_object_under_the_part_size_is_one_plain_get(nodd):
    data = _put(nodd, "small.nc", 2 * MB)

    assert await _adapter(nodd).get("small.nc") == data
    gets = _gets(nodd, "small.nc")
    assert len(gets) == 1
    assert "Range" not in gets[0]


async def test_a_body_that_stalls_once_is_retried_and_arrives_intact(nodd):
    data = _put(nodd, "granule.nc", 2 * MB)
    nodd.stalls["granule.nc"] = 1

    assert await _adapter(nodd).get("granule.nc") == data
    assert len(_gets(nodd, "granule.nc")) == 2


async def test_a_large_object_comes_in_ranged_parts_and_a_stall_refetches_one(nodd):
    data = _put(nodd, "big.nc", 20 * MB)  # 3 parts of up to 8 MB
    nodd.stalls["big.nc"] = 1  # the first part stalls once

    assert await _adapter(nodd).get("big.nc") == data
    ranges = [h.get("Range") for h in _gets(nodd, "big.nc")]
    assert all(ranges), "every GET is a ranged part"
    assert len(ranges) == 4  # 3 parts + the one retried part
    assert ranges[0] == ranges[1], "only the stalled part is fetched again"


async def test_a_body_that_keeps_stalling_surfaces_the_read_timeout(nodd):
    _put(nodd, "stuck.nc", 2 * MB)
    nodd.stalls["stuck.nc"] = 99

    with pytest.raises(ReadTimeoutError):
        await _adapter(nodd).get("stuck.nc")
    assert len(_gets(nodd, "stuck.nc")) == s3_mod.GET_TRANSFER.num_download_attempts


async def test_a_missing_key_fails_at_once(nodd):
    with pytest.raises(ClientError) as raised:
        await _adapter(nodd).get("absent.nc")
    assert raised.value.response["Error"]["Code"] == "404"
    assert [m for m, k, _ in nodd.requests if k == "absent.nc"] == ["HEAD"]


async def test_a_transient_slow_down_is_retried(nodd):
    data = _put(nodd, "busy.nc", MB)
    nodd.faults["busy.nc"] = 503
    nodd.faults_left["busy.nc"] = 1  # the HEAD is throttled once

    assert await _adapter(nodd).get("busy.nc") == data


async def test_an_anonymous_connection_stays_unsigned(nodd):
    _put(nodd, "public.nc", MB)
    await _adapter(nodd).get("public.nc")
    assert nodd.requests, "the server saw the download"
    assert all("Authorization" not in headers for _, _, headers in nodd.requests)


async def test_a_keyed_connection_signs_its_requests(nodd):
    _put(nodd, "private.nc", MB)
    await _adapter(nodd, anonymous=False).get("private.nc")
    assert all("Authorization" in headers for _, _, headers in nodd.requests)


# --- staging end to end (T4) ------------------------------------------------ #

RUN = "11111111-1111-4111-8111-111111111111"


class _Bucket:
    """The platform bucket, as ``stage_inputs`` writes to it."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.objects[Key] = Body


def _staging_plan(keys: list[str]) -> InputPlan:
    return InputPlan(
        manifest={"version": 1, "items": []},
        manifest_key=f"staging/runs/{RUN}/inputs/b/manifest.json",
        fetches=tuple(
            RemoteFetch(f"s3://{BUCKET}/{k}", f"staging/runs/{RUN}/inputs/b/{k}", k, "data")
            for k in keys
        ),
        read_prefixes=(),
    )


async def test_one_stalled_input_no_longer_fails_the_run_s_staging(nodd):
    keys = ["g1.nc", "g2.nc", "g3.nc"]
    data = {k: _put(nodd, k, 2 * MB) for k in keys}
    nodd.stalls["g2.nc"] = 1
    adapter = _adapter(nodd)
    bucket = _Bucket()

    async def fetch(href: str) -> bytes:  # what build_remote_fetcher resolves to
        return await adapter.get(href.removeprefix(f"s3://{BUCKET}/"))

    plan = _staging_plan(keys)
    await stage_inputs(plan, storage_client=bucket, bucket="stac-higher", fetch_remote=fetch)

    for k in keys:
        assert bucket.objects[f"staging/runs/{RUN}/inputs/b/{k}"] == data[k]
    assert plan.manifest_key in bucket.objects


async def test_a_stall_that_never_clears_still_names_the_read_timeout(nodd):
    _put(nodd, "g1.nc", 2 * MB)
    nodd.stalls["g1.nc"] = 99
    adapter = _adapter(nodd)

    async def fetch(href: str) -> bytes:
        return await adapter.get(href.removeprefix(f"s3://{BUCKET}/"))

    with pytest.raises(InputStagingError, match=r"item 'g1.nc' asset 'data'.*ReadTimeoutError"):
        await stage_inputs(
            _staging_plan(["g1.nc"]), storage_client=_Bucket(), bucket="b", fetch_remote=fetch
        )
