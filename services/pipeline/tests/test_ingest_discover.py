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
    adapter = FakeAdapter(entries=[_entry("products/a.tif", etag="v1", mtime=1_700_000_000.0)])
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


# --- #226: one ledger lookup per tick, not one per listed file -------------- #


class _PerFileRepo(FakeIngestRepo):
    """The pre-#226 read: every path looked up on its own. The reference the
    batched lookup has to match."""

    async def get_latest_ledger_many(self, association_id, source_paths):
        found = {}
        for path in source_paths:
            row = await self.get_latest_ledger(association_id, path)
            if row is not None:
                found[path] = row
        return found


def _ledger_snapshot(repo: FakeIngestRepo) -> list[tuple]:
    return sorted(
        (r.source_path, r.version, r.status, r.fingerprint, r.size, r.source_mtime)
        for r in repo.rows.values()
    )


async def test_discover_reads_the_ledger_once_per_tick():
    repo = FakeIngestRepo()
    cfg = parse_ingest_config(
        {"source_path": "products/", "include": ["*.tif"], "settle": "two_polls"}
    )
    adapter = FakeAdapter(
        entries=[_entry(f"products/f{i}.tif", etag=f"e{i}") for i in range(25)]
        + [_entry("products/notes.txt", etag="n"), _entry("products/sub", is_dir=True)]
    )
    await discover_stage(repo, _assoc({}), cfg, adapter)
    assert repo.get_latest_ledger_calls == 0
    # one call, carrying exactly the files that passed the filters, in order
    assert repo.get_latest_ledger_many_calls == [[f"f{i}.tif" for i in range(25)]]

    await discover_stage(repo, _assoc({}), cfg, adapter)
    assert repo.get_latest_ledger_calls == 0
    assert len(repo.get_latest_ledger_many_calls) == 2


async def test_discover_with_nothing_to_look_up_writes_nothing():
    cfg = parse_ingest_config({"source_path": "products/", "include": ["*.tif"]})
    for entries in ([], [_entry("products/notes.txt", etag="n")]):
        repo = FakeIngestRepo()
        result = await discover_stage(repo, _assoc({}), cfg, FakeAdapter(entries=entries))
        assert repo.rows == {}
        assert repo.get_latest_ledger_calls == 0
        # an empty batch is not worth a query
        assert repo.get_latest_ledger_many_calls == []
        assert result.new_seen == 0


async def test_batched_lookup_gives_the_same_ticks_as_per_file_lookups():
    """Three ticks over a listing that changes: new files, an unchanged one
    that settles, one that changes while seen, one re-ingested after it was
    itemized (so its path has two versions), one capped out, one filtered."""
    cfg = parse_ingest_config(
        {
            "source_path": "products/",
            "include": ["*.tif"],
            "settle": "two_polls",
            "max_files_per_poll": 3,
        }
    )
    ticks = [
        [
            _entry("products/a.tif", etag="a1"),
            _entry("products/b.tif", etag="b1"),
            _entry("products/c.tif", etag="c1"),
            _entry("products/d.tif", etag="d1"),
            _entry("products/skip.txt", etag="s"),
        ],
        [
            _entry("products/a.tif", etag="a1"),
            _entry("products/b.tif", etag="b2"),
            _entry("products/c.tif", etag="c1"),
            _entry("products/d.tif", etag="d1"),
        ],
        [
            _entry("products/a.tif", etag="a2"),
            _entry("products/b.tif", etag="b2"),
            _entry("products/c.tif", etag="c1"),
            _entry("products/d.tif", etag="d1"),
            _entry("products/a.tif", etag="a2"),
        ],  # a duplicate listing entry
    ]
    batched, per_file = FakeIngestRepo(), _PerFileRepo()
    for index, entries in enumerate(ticks):
        results = []
        for repo in (batched, per_file):
            if index == 2:
                # a.tif was itemized between polls, so its change is a re-ingest
                row = await repo.get_latest_ledger("assoc1", "a.tif")
                await repo.set_ledger_fields(row.id, status="itemized")
            results.append(
                await discover_stage(repo, _assoc({}), cfg, FakeAdapter(entries=entries))
            )
        assert results[0] == results[1]
        assert _ledger_snapshot(batched) == _ledger_snapshot(per_file)
    # the scenario did exercise several versions of one path
    assert max(r.version for r in batched.rows.values()) >= 2
    assert per_file.get_latest_ledger_calls > 0


async def test_fake_batched_lookup_matches_per_file_lookup():
    repo = FakeIngestRepo()
    for path, versions in (("a.tif", 3), ("b.tif", 1)):
        for version in range(1, versions + 1):
            await repo.insert_ledger_version(
                "assoc1",
                path,
                version=version,
                status="itemized",
                size=1,
                fingerprint=f"{path}-{version}",
            )
    # another link's row under the same path must not leak in
    await repo.insert_ledger_version(
        "other", "a.tif", version=9, status="seen", size=1, fingerprint="x"
    )
    assert await repo.get_latest_ledger_many("assoc1", []) == {}
    paths = ["a.tif", "b.tif", "missing.tif", "a.tif"]
    many = await repo.get_latest_ledger_many("assoc1", paths)
    expected = {}
    for path in paths:
        row = await repo.get_latest_ledger("assoc1", path)
        if row is not None:
            expected[path] = row
    assert many == expected
    assert many["a.tif"].version == 3
    assert "missing.tif" not in many


# --- #344: a bucket-root source path ---------------------------------------- #

_ROOT_TEMPLATE = {
    "source_path": "/",
    "path_template": "hrrr.{Y}{m}{d}/conus/",
    "window": {"begin": "-1d"},
}


async def test_a_root_source_with_a_template_lists_one_prefix_per_day():
    repo = FakeIngestRepo()
    cfg = parse_ingest_config(_ROOT_TEMPLATE)
    adapter = FakeAdapter(entries=[])

    await discover_stage(repo, _assoc({}), cfg, adapter, now=NOW)

    # DISCOVER keeps the root as "/" (it is a real path on SFTP/FTP); every
    # prefix is the root followed by the template, and the S3 adapter drops
    # the leading slash (test_s3_adapter_keys).
    assert adapter.list_calls and all(p.startswith("/hrrr.") for p in adapter.list_calls)
    assert all(p.endswith("/conus/") for p in adapter.list_calls)


async def test_a_root_source_without_a_template_lists_the_root_once():
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "/"})
    adapter = FakeAdapter(entries=[])

    await discover_stage(repo, _assoc({}), cfg, adapter, now=NOW)

    assert adapter.list_calls == ["/"]


def test_a_root_association_keeps_the_full_key_as_the_relative_path():
    key = "hrrr.20261214/conus/hrrr.t12z.wrfsfcf00.grib2"
    assert relative_source_path(key, "/") == key
    assert relative_source_path("/" + key, "/") == key
    # SFTP/FTP: "/" stays a real root-relative path.
    assert source_fetch_path("/", key) == "/" + key


def test_the_reference_href_of_a_root_association_has_no_double_slash():
    from pipeline.connections.adapters.s3 import S3Adapter

    adapter = S3Adapter(
        {"bucket": "noaa-hrrr-bdp-pds", "region": "us-east-1", "anonymous": True}, {}
    )
    key = "hrrr.20261214/conus/hrrr.t12z.wrfsfcf00.grib2"

    href = adapter.public_object_url(source_fetch_path("/", key))

    assert href == f"https://noaa-hrrr-bdp-pds.s3.us-east-1.amazonaws.com/{key}"


def test_the_manifest_source_of_a_root_association_is_rooted_once():
    from pipeline.process.inputs import source_location

    key = "hrrr.20261214/conus/hrrr.t12z.wrfsfcf00.grib2"
    assert source_location(None, "/", key) == "/" + key


async def test_a_templated_listing_that_matches_nothing_warns_once(caplog):
    repo = FakeIngestRepo()
    cfg = parse_ingest_config(_ROOT_TEMPLATE)
    adapter = FakeAdapter(entries=[])

    with caplog.at_level("WARNING", logger="pipeline.ingest.discover"):
        await discover_stage(repo, _assoc({}), cfg, adapter, now=NOW)

    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    record = warnings[0]
    assert record.association_id == "assoc1"
    assert record.prefixes_listed == len(adapter.list_calls)
    assert record.first_prefix == adapter.list_calls[0]
    assert "no entries" in record.getMessage()


async def test_entries_filtered_by_the_window_do_not_warn(caplog):
    repo = FakeIngestRepo()
    cfg = parse_ingest_config(_ROOT_TEMPLATE)
    old = _entry("hrrr.20200101/conus/a.grib2", etag="a", mtime=1_000_000.0)
    adapter = FakeAdapter(entries=[old])

    with caplog.at_level("WARNING", logger="pipeline.ingest.discover"):
        result = await discover_stage(repo, _assoc({}), cfg, adapter, now=NOW)

    assert result.out_of_window >= 1
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


async def test_a_listing_without_a_template_does_not_warn_when_empty(caplog):
    repo = FakeIngestRepo()
    cfg = parse_ingest_config({"source_path": "products/"})

    with caplog.at_level("WARNING", logger="pipeline.ingest.discover"):
        await discover_stage(repo, _assoc({}), cfg, FakeAdapter(entries=[]), now=NOW)

    assert not [r for r in caplog.records if r.levelname == "WARNING"]
