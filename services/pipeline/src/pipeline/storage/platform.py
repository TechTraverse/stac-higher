"""Platform object-store client + staging cleanup primitive (Phase 3, §5.3).

Egress parity with the adapter layer: the endpoint host is vetted through
:func:`resolve_pinned` before any call. For a plaintext (http) custom endpoint —
MinIO — the URL is rewritten to the validated IP (DNS-rebind defence), unless the
host is allowlisted (the compose-internal ``minio``, which resolves privately by
design), in which case the hostname is kept. This mirrors ``S3Adapter`` but for
the platform's own bucket rather than a user connection, under the platform's
keys or its workload identity (the AWS default credential chain, when the keys
are unset).
"""

from __future__ import annotations

import datetime as dt
import functools
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, BinaryIO, Protocol
from urllib.parse import urlparse

import boto3
from botocore.client import Config

from pipeline.config import Settings
from pipeline.connections.egress import EgressBlocked, resolve_pinned
from pipeline.ingest.raster_io import RasterLocation


class S3Like(Protocol):
    """The slice of a boto3 S3 client the platform primitives use."""

    def get_paginator(self, operation_name: str) -> Any: ...
    def delete_objects(self, **kwargs: Any) -> Any: ...
    def put_object(self, **kwargs: Any) -> Any: ...
    def get_object(self, **kwargs: Any) -> Any: ...
    def head_object(self, **kwargs: Any) -> Any: ...
    def copy_object(self, **kwargs: Any) -> Any: ...
    def upload_fileobj(self, Fileobj: Any, Bucket: str, Key: str, **kwargs: Any) -> None: ...
    def copy(self, CopySource: dict[str, str], Bucket: str, Key: str, **kwargs: Any) -> None: ...


def pinned_endpoint_url(
    endpoint: str | None,
    region: str,
    allow_hosts: frozenset[str],
) -> str | None:
    """Vet the endpoint host and return the ``endpoint_url`` for boto3.

    ``None`` => no custom endpoint (real AWS): let boto3 resolve the regional
    host. A custom http endpoint is IP-pinned; an allowlisted or https host
    keeps its hostname. Raises :class:`EgressBlocked` for a disallowed host.
    """
    host = urlparse(endpoint).hostname if endpoint else f"s3.{region}.amazonaws.com"
    if not host:
        raise EgressBlocked(f"staging S3 endpoint has no host: {endpoint!r}")
    pinned = resolve_pinned(host, allow_hosts)
    if not endpoint:
        return None
    parsed = urlparse(endpoint)
    if pinned and parsed.scheme == "http":
        netloc = pinned[0] if not parsed.port else f"{pinned[0]}:{parsed.port}"
        return parsed._replace(netloc=netloc).geturl()
    return endpoint


def static_s3_credentials(settings: Settings) -> dict[str, str]:
    """The platform's static keys as boto3 kwargs, or ``{}`` when unset so
    boto3 resolves the AWS default credential chain (workload identity)."""
    if settings.staging_s3_access_key is None or settings.staging_s3_secret_key is None:
        return {}
    return {
        "aws_access_key_id": settings.staging_s3_access_key,
        "aws_secret_access_key": settings.staging_s3_secret_key,
    }


@functools.cache
def default_chain_session(region: str) -> boto3.Session:
    """One default-chain ``boto3.Session`` per region and process, so the chain
    is resolved once and its credentials refresh through botocore."""
    return boto3.Session(region_name=region)


def build_platform_client(settings: Settings) -> Any:
    """Construct a boto3 S3 client for the platform bucket (egress-pinned)."""
    endpoint_url = pinned_endpoint_url(
        settings.staging_s3_endpoint,
        settings.staging_s3_region,
        settings.egress_allow_hosts,
    )
    boto_config = Config(
        s3={
            "addressing_style": "path"
            if settings.staging_s3_force_path_style
            else "auto"
        },
        connect_timeout=10,
        read_timeout=30,
        retries={"max_attempts": 2},
    )
    return boto3.client(
        "s3",
        region_name=settings.staging_s3_region,
        endpoint_url=endpoint_url,
        config=boto_config,
        **static_s3_credentials(settings),
    )


@dataclass(frozen=True)
class PlatformS3Access:
    """What a GDAL session needs to read the platform bucket in place (M3-C):
    the PINNED endpoint (egress parity with `build_platform_client`) and the
    platform's keys (``None`` => the default credential chain). Frozen and never logged."""

    endpoint_url: str | None
    region: str
    access_key: str | None = field(repr=False)
    secret_key: str | None = field(repr=False)
    force_path_style: bool


def platform_s3_access(settings: Settings) -> PlatformS3Access:
    return PlatformS3Access(
        endpoint_url=pinned_endpoint_url(
            settings.staging_s3_endpoint, settings.staging_s3_region, settings.egress_allow_hosts
        ),
        region=settings.staging_s3_region,
        access_key=settings.staging_s3_access_key,
        secret_key=settings.staging_s3_secret_key,
        force_path_style=settings.staging_s3_force_path_style,
    )


def gdal_endpoint(endpoint_url: str | None) -> str | None:
    """`AWSSession(endpoint_url=...)` wants ``host[:port]`` with no scheme."""
    if not endpoint_url:
        return None
    parsed = urlparse(endpoint_url)
    return parsed.netloc or None


def gdal_session_options(
    endpoint_url: str | None, force_path_style: bool, gdal_cachemax_mb: int | None
) -> dict[str, str]:
    """The `rasterio.Env` kwargs a custom endpoint needs. rasterio refuses raw
    `AWS_*` options except these two (S-E caveat): plaintext endpoints need
    `AWS_HTTPS=NO`, path-style ones `AWS_VIRTUAL_HOSTING=FALSE`."""
    options: dict[str, str] = {}
    if endpoint_url and urlparse(endpoint_url).scheme == "http":
        options["AWS_HTTPS"] = "NO"
    if endpoint_url and force_path_style:
        options["AWS_VIRTUAL_HOSTING"] = "FALSE"
    if gdal_cachemax_mb is not None:
        options["GDAL_CACHEMAX"] = str(gdal_cachemax_mb)
    return options


def raster_location(
    access: PlatformS3Access, bucket: str, key: str, *, gdal_cachemax_mb: int
) -> RasterLocation:
    """`/vsis3/<bucket>/<key>` under the platform's session (copy-mode EXTRACT).

    Without keys the session is the cached default-chain one."""
    from rasterio.session import AWSSession

    if access.access_key is None or access.secret_key is None:
        # Workload identity: rasterio freezes botocore's refreshable chain
        # credentials into the GDAL options on each read.
        session = AWSSession(
            session=default_chain_session(access.region),
            endpoint_url=gdal_endpoint(access.endpoint_url),
        )
    else:
        session = AWSSession(
            aws_access_key_id=access.access_key,
            aws_secret_access_key=access.secret_key,
            region_name=access.region,
            endpoint_url=gdal_endpoint(access.endpoint_url),
        )
    return RasterLocation(
        uri=f"/vsis3/{bucket}/{key}",
        session=session,
        options=gdal_session_options(
            access.endpoint_url, access.force_path_style, gdal_cachemax_mb
        ),
    )


def put_object(
    client: S3Like,
    bucket: str,
    key: str,
    data: bytes,
    *,
    content_type: str | None = None,
) -> None:
    """Write ``data`` to the platform bucket at ``key`` (ingest FETCH → canonical).

    Pure over an injected client (no network in tests). Synchronous boto3 —
    callers on the event loop wrap it in ``asyncio.to_thread``. The bytes are
    fully buffered by the caller; streaming/multipart for envelope-scale assets
    is deferred (ISSUES I-19).
    """
    kwargs: dict[str, Any] = {"Bucket": bucket, "Key": key, "Body": data}
    if content_type:
        kwargs["ContentType"] = content_type
    client.put_object(**kwargs)


def get_object(client: S3Like, bucket: str, key: str) -> bytes:
    """Read the object at ``key`` back as bytes (ingest EXTRACT reads what FETCH
    stored). Pure over an injected client; synchronous boto3 — wrap in
    ``asyncio.to_thread`` on the event loop. Fully buffered (ISSUES I-19).
    """
    resp = client.get_object(Bucket=bucket, Key=key)
    return resp["Body"].read()


def get_object_range(client: S3Like, bucket: str, key: str, byte_range: str) -> bytes:
    """Ranged GET: reads at most the requested byte range, never the full
    object (C-2 M1 fix: the scanner's result.json is untrusted, and a
    compromised scanner could swap it for an oversized object between a HEAD
    pre-check and a full read -- the cap has to be enforced by the GET's own
    returned length, not by trusting an earlier HEAD). ``byte_range`` is an
    HTTP Range header value, e.g. ``"bytes=0-1048576"``. Pure over an
    injected client; synchronous boto3 -- wrap in ``asyncio.to_thread``."""
    resp = client.get_object(Bucket=bucket, Key=key, Range=byte_range)
    return resp["Body"].read()


def head_object(client: S3Like, bucket: str, key: str) -> tuple[str, int]:
    """Quote-stripped ETag + size of the object at ``key`` — the server-side
    copy path's fingerprint source (delivery B-ii; no byte read). Pure over an
    injected client; synchronous boto3 — wrap in ``asyncio.to_thread``."""
    resp = client.head_object(Bucket=bucket, Key=key)
    return (resp.get("ETag") or "").strip('"'), int(resp["ContentLength"])


def copy_object(client: S3Like, bucket: str, src_key: str, dest_key: str) -> None:
    """Same-bucket server-side ``CopyObject`` — finalize's staging→canonical
    move primitive (Phase 7 §6.1 step 4). No bytes stream through the worker,
    so the I-19 buffering ceiling does not apply to the move. Pure over an
    injected client; synchronous boto3 — wrap in ``asyncio.to_thread``."""
    client.copy_object(
        Bucket=bucket,
        Key=dest_key,
        CopySource={"Bucket": bucket, "Key": src_key},
    )


def upload_stream(
    client: S3Like, bucket: str, key: str, body: BinaryIO, *, chunk_bytes: int, concurrency: int
) -> tuple[str, int]:
    """Streamed multipart upload of ``body`` (M3-C): boto3's transfer manager
    reads `chunk_bytes` parts with at most `concurrency` in flight, so worker
    memory is bounded by roughly ``(concurrency + 1) * chunk_bytes`` (the "+1"
    is s3transfer's own in-flight submission chunk), not by the object.
    ``body`` is non-seekable (`HashingStream` deliberately exposes only
    `read`), so s3transfer buffers read-ahead chunks separately from the
    in-flight ones, gated by `max_in_memory_upload_chunks` — left at its
    default (10) that ceiling dominates the bound (~(10 + 1) * chunk_bytes
    regardless of `concurrency`), so it is pinned to `concurrency` here to
    keep the product the actual envelope. Returns the sha256 hex digest and
    byte count of what went through. Synchronous — wrap in
    ``asyncio.to_thread``."""
    from boto3.s3.transfer import TransferConfig

    from pipeline.ingest.transfer import HashingStream

    hashing = HashingStream(body)
    config = TransferConfig(
        multipart_threshold=chunk_bytes,
        multipart_chunksize=chunk_bytes,
        max_concurrency=concurrency,
        use_threads=True,
    )
    # `max_in_memory_upload_chunks` (read-ahead buffering for a non-seekable
    # fileobj) isn't a constructor kwarg on boto3's TransferConfig wrapper in
    # this botocore version, but it IS a plain attribute inherited from
    # s3transfer's own TransferConfig — set it directly rather than leaving
    # it at the library default of 10, which would dominate the envelope.
    config.max_in_memory_upload_chunks = concurrency
    client.upload_fileobj(hashing, bucket, key, Config=config)
    return hashing.hexdigest(), hashing.size


def copy_from_bucket(
    client: S3Like,
    src_bucket: str,
    src_key: str,
    bucket: str,
    key: str,
    *,
    chunk_bytes: int,
    concurrency: int,
) -> None:
    """Server-side copy from ANOTHER bucket on the platform endpoint into the
    platform bucket (M3-C FETCH fast path). boto3's managed `copy` switches to
    multipart copy above the threshold, so objects over 5 GB work. Raises when
    the platform keys cannot read ``src_bucket`` — the caller streams instead.
    Synchronous — wrap in ``asyncio.to_thread``."""
    from boto3.s3.transfer import TransferConfig

    client.copy(
        {"Bucket": src_bucket, "Key": src_key},
        bucket,
        key,
        Config=TransferConfig(
            multipart_threshold=chunk_bytes,
            multipart_chunksize=chunk_bytes,
            max_concurrency=concurrency,
        ),
    )


def delete_object(client: S3Like, bucket: str, key: str) -> None:
    """Delete ONE object — finalize's post-move staged-original removal (the
    §6.4 named deletion call site: only ever invoked after the canonical copy
    is checksum-verified and the item is upserted). Pure over an injected
    client; synchronous boto3 — wrap in ``asyncio.to_thread``."""
    client.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": key}]})


def _iter_objects(client: S3Like, bucket: str, prefix: str) -> Iterator[dict[str, Any]]:
    """Every ``list_objects_v2`` ``Contents`` entry under ``prefix``, across
    pages. The one paginator the ``list_*`` projections below share."""
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        yield from page.get("Contents", [])


def list_keys(client: S3Like, bucket: str, prefix: str) -> list[str]:
    """Every object key under ``prefix``, paginated.

    Pure over an injected client (no network in tests). Callers on the event
    loop wrap it in ``asyncio.to_thread``. Unbounded by design at this layer —
    the caller bounds it (a process run's output prefix is one run's work);
    a cap here would silently truncate someone's outputs.
    """
    return [obj["Key"] for obj in _iter_objects(client, bucket, prefix)]


def list_objects(client: S3Like, bucket: str, prefix: str) -> list[tuple[str, dt.datetime]]:
    """Every ``(key, LastModified)`` under ``prefix``, paginated (C-4: the
    scan retention leg judges objects by key AND age). Pure over an injected
    client; synchronous boto3, so wrap it in ``asyncio.to_thread``."""
    return [(obj["Key"], obj["LastModified"]) for obj in _iter_objects(client, bucket, prefix)]


def list_sizes(client: S3Like, bucket: str, prefix: str) -> list[tuple[str, int]]:
    """Every ``(key, Size)`` under ``prefix``, paginated (Z-6: a cube
    repository's per-kind size readout). Pure over an injected client;
    synchronous boto3, so wrap it in ``asyncio.to_thread``."""
    return [(obj["Key"], int(obj["Size"])) for obj in _iter_objects(client, bucket, prefix)]


def delete_keys(client: S3Like, bucket: str, keys: Sequence[str]) -> int:
    """Delete exactly these keys, 1000 per ``DeleteObjects`` call (its cap).
    Deleting a key that is already gone is not an error. Returns the number
    of keys sent."""
    pending = list(keys)
    for start in range(0, len(pending), 1000):
        batch = [{"Key": key} for key in pending[start : start + 1000]]
        client.delete_objects(Bucket=bucket, Delete={"Objects": batch})
    return len(pending)


@dataclass(frozen=True)
class DeleteOutcome:
    deleted: tuple[str, ...]
    #: key -> "Code: Message" from the response's ``Errors``
    failed: dict[str, str]


def delete_key_batch(client: S3Like, bucket: str, keys: Sequence[str]) -> DeleteOutcome:
    """ONE ``DeleteObjects`` call for up to 1000 keys (M3-F, the collector's
    bulk primitive). Unlike :func:`delete_keys` it checks the response: Quiet
    mode lists only failures, mapped back per key so the caller keeps exactly
    those marks open. A key that no longer exists is a success (S3
    semantics). Synchronous boto3 -- wrap in ``asyncio.to_thread``."""
    if len(keys) > 1000:
        raise ValueError(f"DeleteObjects takes at most 1000 keys, got {len(keys)}")
    if not keys:
        return DeleteOutcome(deleted=(), failed={})
    response = client.delete_objects(
        Bucket=bucket,
        Delete={"Objects": [{"Key": k} for k in keys], "Quiet": True},
    )
    failed = {
        str(e["Key"]): f"{e.get('Code', 'Error')}: {e.get('Message', '')}"
        for e in (response or {}).get("Errors", [])
        if e.get("Key")
    }
    return DeleteOutcome(deleted=tuple(k for k in keys if k not in failed), failed=failed)


def cleanup_expired(
    client: S3Like,
    bucket: str,
    prefix: str,
    cutoff: dt.datetime,
    *,
    protected_prefixes: frozenset[str] = frozenset(),
) -> int:
    """Delete objects under ``prefix`` last modified before ``cutoff``.

    Pure over an injected client (no network in tests). Returns the number of
    objects deleted. ``cutoff`` must be timezone-aware (boto3 ``LastModified``
    is tz-aware UTC). ``protected_prefixes`` (Phase 7 §4.1 — the ledger clock):
    keys under any of these prefixes are never deleted regardless of mtime —
    the staged_uploads ledger row's age, not object mtime, governs a live
    upload session's expiry.
    """
    deleted = 0
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        # list_objects_v2 caps a page at 1000 keys and DeleteObjects caps a call
        # at 1000, so one page is at most one delete — delete as we go rather
        # than buffering every expired key across all pages in memory.
        batch = [
            {"Key": obj["Key"]}
            for obj in page.get("Contents", [])
            if obj["LastModified"] < cutoff
            and not any(obj["Key"].startswith(p) for p in protected_prefixes)
        ]
        if batch:
            client.delete_objects(Bucket=bucket, Delete={"Objects": batch})
            deleted += len(batch)
    return deleted


def delete_prefix(client: S3Like, bucket: str, prefix: str) -> int:
    """Delete EVERY object under ``prefix`` (asset GC's collector primitive —
    M2-F, ADR 0011). Pure over an injected client; synchronous boto3 — wrap in
    ``asyncio.to_thread``. Returns the number of objects deleted; a prefix
    with nothing under it (reference-mode item, already-collected key) is a
    normal zero, not an error.
    """
    if not prefix or prefix == "/":  # never let a mangled mark empty the bucket
        raise ValueError(f"refusing to delete unscoped prefix: {prefix!r}")
    deleted = 0
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        batch = [{"Key": obj["Key"]} for obj in page.get("Contents", [])]
        if batch:
            client.delete_objects(Bucket=bucket, Delete={"Objects": batch})
            deleted += len(batch)
    return deleted
