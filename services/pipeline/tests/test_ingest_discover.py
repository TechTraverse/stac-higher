"""DISCOVER stage: settled-check state machine + path normalization."""

from __future__ import annotations

import datetime as dt

import pytest

from _ingest_fake import FakeAdapter, FakeIngestRepo
from pipeline.connections.adapters.base import FileEntry
from pipeline.connections.repo import ConnectionRow
from pipeline.ingest.config import parse_ingest_config
from pipeline.ingest.discover import (
    discover_stage,
    fingerprint_of,
    relative_source_path,
    source_fetch_path,
)
from pipeline.ingest.repo import IngestAssociation


def _assoc(config: dict) -> IngestAssociation:
    conn = ConnectionRow(
        id="conn1", name="src", protocol="s3", config={}, credentials=None, host_key=None
    )
    return IngestAssociation(
        id="assoc1",
        collection_id="sentinel-2",
        config=config,
        connection=conn,
    )


def _entry(path, *, size=100, etag=None, mtime=1_700_000_000.0, is_dir=False):
    return FileEntry(path=path, size=size, etag=etag, mtime=mtime, is_dir=is_dir)


# --- path helpers ---------------------------------------------------------- #


def test_relative_source_path_strips_s3_style_prefix():
    assert relative_source_path("products/a.tif", "products/") == "a.tif"
    assert relative_source_path("products/sub/a.tif", "products") == "sub/a.tif"


def test_relative_source_path_leaves_bare_name():
    # SFTP/FTP already return names relative to the listed prefix.
    assert relative_source_path("scene.tif", "in") == "scene.tif"


def test_source_fetch_path_roundtrips_both_conventions():
    # s3 key reconstruction equals the original key.
    assert source_fetch_path("products/", "a.tif") == "products/a.tif"
    # sftp/ftp: root-relative path get() re-resolves under root_path.
    assert source_fetch_path("in", "scene.tif") == "in/scene.tif"


def test_fingerprint_prefers_etag_then_size_mtime():
    assert fingerprint_of(_entry("a", etag="abc")) == "abc"
    assert fingerprint_of(_entry("a", size=10, mtime=1234.9)) == "10:1234"
    assert fingerprint_of(_entry("a", size=10, mtime=None)) == "10:"
    assert fingerprint_of(_entry("a", size=None, mtime=None)) is None


# --- state machine --------------------------------------------------------- #
#
# These pin the TWO-POLL settled window, so they ask for it explicitly: since
# G-3 an s3 source (which `_assoc`/`FakeAdapter` model) settles on first sight
# by default, and the window is what these tests are about.


async def test_new_file_recorded_as_seen():
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "products/", "settle": "two_polls"})
    adapter = FakeAdapter(entries=[_entry("products/a.tif", etag="v1")])
    # config is passed directly; the stage does not read association.config.
    result = await discover_stage(repo, _assoc({}), cfg, adapter)
    assert result.new_seen == 1
    row = await repo.get_latest_ledger("assoc1", "a.tif")
    assert row is not None
    assert row.status == "seen"
    assert row.fingerprint == "v1"
    assert row.version == 1


async def test_discover_persists_the_listed_mtime():
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "products/", "settle": "two_polls"})
    adapter = FakeAdapter(
        entries=[_entry("products/a.tif", etag="v1", mtime=1_700_000_000.0)]
    )
    await discover_stage(repo, _assoc({}), cfg, adapter)
    row = await repo.get_latest_ledger("assoc1", "a.tif")
    assert row.source_mtime == dt.datetime.fromtimestamp(1_700_000_000.0, tz=dt.UTC)


async def test_unchanged_second_poll_settles():
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "products/", "settle": "two_polls"})
    adapter = FakeAdapter(entries=[_entry("products/a.tif", etag="v1")])
    await discover_stage(repo, _assoc({}), cfg, adapter)
    result = await discover_stage(repo, _assoc({}), cfg, adapter)
    assert result.settled == 1
    row = await repo.get_latest_ledger("assoc1", "a.tif")
    assert row.status == "settled"


async def test_changed_while_seen_resets_window():
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "products/", "settle": "two_polls"})
    v1 = FakeAdapter(entries=[_entry("products/a.tif", etag="v1")])
    await discover_stage(repo, _assoc({}), cfg, v1)
    result = await discover_stage(
        repo, _assoc({}), cfg, FakeAdapter(entries=[_entry("products/a.tif", etag="v2")])
    )
    assert result.changed_while_seen == 1
    row = await repo.get_latest_ledger("assoc1", "a.tif")
    assert row.status == "seen"
    assert row.fingerprint == "v2"


async def test_settled_then_changed_reverts_to_seen():
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "products/", "settle": "two_polls"})
    stable = FakeAdapter(entries=[_entry("products/a.tif", etag="v1")])
    await discover_stage(repo, _assoc({}), cfg, stable)
    await discover_stage(repo, _assoc({}), cfg, stable)  # → settled
    result = await discover_stage(
        repo, _assoc({}), cfg, FakeAdapter(entries=[_entry("products/a.tif", etag="v2")])
    )
    assert result.unsettled == 1
    row = await repo.get_latest_ledger("assoc1", "a.tif")
    assert row.status == "seen"


async def test_directories_and_filtered_files_skipped():
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "products/", "include": ["**/*.tif"]})
    adapter = FakeAdapter(
        entries=[
            _entry("products/sub", is_dir=True),
            _entry("products/a.tif", etag="v1"),
            _entry("products/notes.txt", etag="t1"),
        ]
    )
    result = await discover_stage(repo, _assoc({}), cfg, adapter)
    # This pins FILTERING, not the settled window: one match accepted (settled
    # on first sight, since the source is s3), one filtered out, the directory
    # ignored.
    assert result.settled == 1
    assert result.skipped == 1
    assert await repo.get_latest_ledger("assoc1", "notes.txt") is None


async def test_unfingerprintable_file_skipped():
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "in"})
    adapter = FakeAdapter(entries=[_entry("scene.tif", size=None, mtime=None, etag=None)])
    result = await discover_stage(repo, _assoc({}), cfg, adapter)
    assert result.unfingerprinted == 1
    assert await repo.get_latest_ledger("assoc1", "scene.tif") is None


async def test_reingest_on_change_after_itemized():
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "products/"})
    # seed an itemized v1
    eid = await repo.insert_ledger_version(
        "assoc1", "a.tif", version=1, status="itemized", size=100, fingerprint="v1", item_id="a"
    )
    await repo.set_ledger_fields(eid, status="itemized")
    result = await discover_stage(
        repo, _assoc({}), cfg, FakeAdapter(entries=[_entry("products/a.tif", etag="v2")])
    )
    assert result.reingest == 1
    row = await repo.get_latest_ledger("assoc1", "a.tif")
    assert row.version == 2
    assert row.status == "seen"
    assert row.item_id == "a"  # same product


async def test_itemized_unchanged_is_noop():
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "products/"})
    await repo.insert_ledger_version(
        "assoc1", "a.tif", version=1, status="itemized", size=100, fingerprint="v1", item_id="a"
    )
    result = await discover_stage(
        repo, _assoc({}), cfg, FakeAdapter(entries=[_entry("products/a.tif", etag="v1")])
    )
    assert result.unchanged == 1
    assert (await repo.get_latest_ledger("assoc1", "a.tif")).version == 1


@pytest.mark.parametrize("status", ["failed", "abandoned"])
async def test_a_parked_file_with_unchanged_bytes_stays_parked(status):
    """#75: a dismissed (abandoned) file behaves like a failed one: a poll
    that sees the same bytes leaves it alone."""
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "products/"})
    await repo.insert_ledger_version(
        "assoc1", "a.tif", version=1, status=status, size=100, fingerprint="v1"
    )
    result = await discover_stage(
        repo, _assoc({}), cfg, FakeAdapter(entries=[_entry("products/a.tif", etag="v1")])
    )
    assert result.reingest == 0
    row = await repo.get_latest_ledger("assoc1", "a.tif")
    assert (row.version, row.status) == (1, status)


@pytest.mark.parametrize("status", ["failed", "abandoned"])
async def test_a_parked_file_with_new_bytes_starts_a_new_version(status):
    """#75: new bytes are a new file: even a dismissed one gets a fresh try."""
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "products/"})
    await repo.insert_ledger_version(
        "assoc1", "a.tif", version=1, status=status, size=100, fingerprint="v1"
    )
    result = await discover_stage(
        repo, _assoc({}), cfg, FakeAdapter(entries=[_entry("products/a.tif", etag="v2")])
    )
    assert result.reingest == 1
    row = await repo.get_latest_ledger("assoc1", "a.tif")
    assert (row.version, row.status) == (2, "seen")


# --- settle mode (G-3) ----------------------------------------------------- #


def test_effective_settle_defaults_by_protocol():
    """S3 objects are atomically visible — a key exists only once its PUT
    completed — so the second poll only adds latency. FTP/SFTP uploads ARE
    visible mid-write, so they keep the window."""
    from pipeline.ingest.config import effective_settle

    auto = parse_ingest_config({"source_path": "products/"})
    assert effective_settle(auto, "s3") == "immediate"
    assert effective_settle(auto, "sftp") == "two_polls"
    assert effective_settle(auto, "ftp") == "two_polls"

    forced = parse_ingest_config({"source_path": "products/", "settle": "two_polls"})
    assert effective_settle(forced, "s3") == "two_polls"
    eager = parse_ingest_config({"source_path": "products/", "settle": "immediate"})
    assert effective_settle(eager, "sftp") == "immediate"


async def test_s3_source_settles_a_new_file_on_first_sight():
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "products/"})
    adapter = FakeAdapter(entries=[_entry("products/a.tif", etag="v1", size=10)])

    result = await discover_stage(repo, _assoc({}), cfg, adapter)

    assert result.settled == 1 and result.new_seen == 0
    assert result.settled_bytes == 10
    row = await repo.get_latest_ledger("assoc1", "a.tif")
    assert row.status == "settled"
    assert row.fingerprint == "v1"


async def test_forcing_two_polls_on_an_s3_source_keeps_the_window():
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "products/", "settle": "two_polls"})
    adapter = FakeAdapter(entries=[_entry("products/a.tif", etag="v1")])

    result = await discover_stage(repo, _assoc({}), cfg, adapter)

    assert result.new_seen == 1 and result.settled == 0
    row = await repo.get_latest_ledger("assoc1", "a.tif")
    assert row.status == "seen"


async def test_an_sftp_source_still_needs_two_polls_by_default():
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "in"})
    adapter = FakeAdapter(entries=[_entry("scene.tif", etag="v1")], protocol="sftp")

    result = await discover_stage(repo, _assoc({}), cfg, adapter)

    assert result.new_seen == 1 and result.settled == 0


async def test_an_immediately_settled_file_that_changes_reverts_to_seen():
    """Immediate settling is a latency choice, not a promise: if the object
    does change before FETCH, the existing settled→seen guard still catches
    it."""
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "products/"})
    await discover_stage(
        repo, _assoc({}), cfg, FakeAdapter(entries=[_entry("products/a.tif", etag="v1")])
    )
    await discover_stage(
        repo, _assoc({}), cfg, FakeAdapter(entries=[_entry("products/a.tif", etag="v2")])
    )

    row = await repo.get_latest_ledger("assoc1", "a.tif")
    assert row.status == "seen"
    assert row.fingerprint == "v2"


# --- date window (W-1) ----------------------------------------------------- #

NOW = dt.datetime(2026, 9, 2, 18, 30, tzinfo=dt.UTC)


def _at(hours_ago: float) -> float:
    return (NOW - dt.timedelta(hours=hours_ago)).timestamp()


async def test_entries_outside_the_window_are_skipped_and_counted():
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "products/", "window": {"begin": "-2h"}})
    adapter = FakeAdapter(
        entries=[
            _entry("products/fresh.tif", etag="v1", mtime=_at(1)),
            _entry("products/stale.tif", etag="v2", mtime=_at(5)),
        ]
    )

    result = await discover_stage(repo, _assoc({}), cfg, adapter, now=NOW)

    assert result.out_of_window == 1
    assert await repo.get_latest_ledger("assoc1", "fresh.tif") is not None
    assert await repo.get_latest_ledger("assoc1", "stale.tif") is None


async def test_an_entry_with_no_mtime_is_skipped_when_a_window_is_set():
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "products/", "window": {"begin": "-2h"}})
    adapter = FakeAdapter(entries=[_entry("products/a.tif", etag="v1", mtime=None)])

    result = await discover_stage(repo, _assoc({}), cfg, adapter, now=NOW)

    assert result.undateable == 1
    assert await repo.get_latest_ledger("assoc1", "a.tif") is None


async def test_an_entry_with_no_mtime_is_admitted_when_no_window_is_set():
    # The window is what makes a missing timestamp disqualifying; without one
    # the etag still fingerprints the file perfectly well.
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "products/"})
    adapter = FakeAdapter(entries=[_entry("products/a.tif", etag="v1", mtime=None)])

    result = await discover_stage(repo, _assoc({}), cfg, adapter, now=NOW)

    assert result.undateable == 0
    assert await repo.get_latest_ledger("assoc1", "a.tif") is not None


async def test_the_template_lists_one_prefix_per_hour_in_the_window():
    repo = FakeIngestRepo()
    cfg = parse_ingest_config(
        {
            "source_path": "ABI-L2-MCMIPC/",
            "path_template": "{Y}/{j}/{H}/",
            "window": {"begin": "-2h"},
        }
    )
    adapter = FakeAdapter(entries=[])

    result = await discover_stage(repo, _assoc({}), cfg, adapter, now=NOW)

    assert adapter.list_calls == [
        "ABI-L2-MCMIPC/2026/245/16/",
        "ABI-L2-MCMIPC/2026/245/17/",
        "ABI-L2-MCMIPC/2026/245/18/",
    ]
    assert result.prefixes_listed == 3


async def test_without_a_template_the_source_path_is_listed_once():
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "products/", "window": {"begin": "-2h"}})
    adapter = FakeAdapter(entries=[])

    await discover_stage(repo, _assoc({}), cfg, adapter, now=NOW)

    assert adapter.list_calls == ["products/"]


async def test_the_per_poll_cap_admits_the_oldest_first_and_defers_the_rest():
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "products/", "max_files_per_poll": 2})
    adapter = FakeAdapter(
        entries=[
            _entry("products/c.tif", etag="c", mtime=_at(1)),
            _entry("products/a.tif", etag="a", mtime=_at(3)),
            _entry("products/b.tif", etag="b", mtime=_at(2)),
        ]
    )

    result = await discover_stage(repo, _assoc({}), cfg, adapter, now=NOW)

    assert result.deferred_by_cap == 1
    assert await repo.get_latest_ledger("assoc1", "a.tif") is not None
    assert await repo.get_latest_ledger("assoc1", "b.tif") is not None
    assert await repo.get_latest_ledger("assoc1", "c.tif") is None


async def test_the_cap_does_not_count_files_already_in_the_ledger():
    # Otherwise a steady state of known files would starve new arrivals.
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "products/", "max_files_per_poll": 1})
    adapter = FakeAdapter(entries=[_entry("products/a.tif", etag="a", mtime=_at(2))])
    await discover_stage(repo, _assoc({}), cfg, adapter, now=NOW)

    adapter.entries.append(_entry("products/b.tif", etag="b", mtime=_at(1)))
    result = await discover_stage(repo, _assoc({}), cfg, adapter, now=NOW)

    assert await repo.get_latest_ledger("assoc1", "b.tif") is not None
    assert result.deferred_by_cap == 0
