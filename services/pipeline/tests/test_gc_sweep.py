"""M2-F retention & collection ticks (spec §5, ADR 0011)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

import pytest

from pipeline.gc.repo import DueMark, GcRepo, RetentionCollection
from pipeline.gc.sweep import SUPERSEDED_NOTE, collect_tick, item_prefix, retention_tick
from pipeline.storage.platform import DeleteOutcome, delete_prefix


@dataclass
class FakeGcRepo(GcRepo):
    collections: list[RetentionCollection] = field(default_factory=list)
    #: collection_id -> expired item ids the query would return
    expired: dict[str, list[str]] = field(default_factory=dict)
    marks: list[dict] = field(default_factory=list)
    deleted_items: list[tuple[str, str]] = field(default_factory=list)
    due: list[DueMark] = field(default_factory=list)
    collected: list[str] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)
    delete_ok: bool = True
    #: collection ids whose expiry query raises / item ids whose delete raises
    list_raises: set[str] = field(default_factory=set)
    delete_raises: set[str] = field(default_factory=set)
    #: item ids (collection, id) still in the catalog; the collector's guard
    catalog: set[tuple[str, str]] = field(default_factory=set)
    item_exists_raises: bool = False
    #: called inside item_exists (after it answers) to inject an interleaving
    after_item_exists: Callable[[], None] | None = None
    superseded: list[tuple[str, str]] = field(default_factory=list)
    closed_prefixes: set[str] = field(default_factory=set)

    async def list_gc_collections(self) -> list[RetentionCollection]:
        return list(self.collections)

    #: (collection_id, retention_days, limit, retention_max_items) per call
    expired_calls: list[tuple[str, int | None, int, int | None]] = field(default_factory=list)

    async def list_expired_items(
        self,
        collection_id: str,
        retention_days: int | None,
        limit: int,
        *,
        retention_max_items: int | None = None,
    ) -> list[str]:
        self.expired_calls.append((collection_id, retention_days, limit, retention_max_items))
        if collection_id in self.list_raises:
            raise RuntimeError("statement timeout")
        return list(self.expired.get(collection_id, []))[:limit]

    async def mark_asset_prefix(
        self,
        prefix: str,
        collection_id: str,
        item_id: str | None,
        reason: str,
        grace_days: int,
    ) -> bool:
        if any(m["prefix"] == prefix and prefix not in self.closed_prefixes for m in self.marks):
            return False  # open-key unique index (closed marks do not count)
        self.closed_prefixes.discard(prefix)  # a new OPEN mark replaces the closed one
        self.marks.append(
            {
                "prefix": prefix,
                "collection_id": collection_id,
                "item_id": item_id,
                "reason": reason,
                "grace_days": grace_days,
            }
        )
        return True

    async def delete_item(self, item_id: str, collection_id: str) -> bool:
        if item_id in self.delete_raises:
            raise RuntimeError("deadlock detected")
        if not self.delete_ok:
            return False
        self.deleted_items.append((collection_id, item_id))
        self.catalog.discard((collection_id, item_id))
        return True

    async def item_exists(self, item_id: str, collection_id: str) -> bool:
        if self.item_exists_raises:
            raise RuntimeError("connection refused")
        answer = (collection_id, item_id) in self.catalog
        if self.after_item_exists is not None:
            self.after_item_exists()
        return answer

    async def existing_items(self, pairs):
        if self.item_exists_raises:
            raise RuntimeError("connection refused")
        answer = {p for p in pairs if p in self.catalog}
        if self.after_item_exists is not None:
            self.after_item_exists()
        return answer

    async def list_due_marks(self, limit: int) -> list[DueMark]:
        return list(self.due)[:limit]

    async def record_collected_many(self, mark_ids):
        self.collected.extend(mark_ids)
        self.due = [m for m in self.due if m.id not in set(mark_ids)]

    async def record_collect_errors(self, errors):
        self.errors.extend(errors)

    async def count_due_marks(self) -> int:
        return len(self.due)

    async def supersede_mark(
        self, mark_id: str, note: str, collection_id: str, item_id: str
    ) -> bool:
        if (collection_id, item_id) not in self.catalog:
            return False  # atomic existence check: the item is gone, stay open
        self.superseded.append((mark_id, note))
        self.closed_prefixes.update(m.object_key for m in self.due if m.id == mark_id)
        self.due = [m for m in self.due if m.id != mark_id]
        return True

    async def record_collected(self, mark_id: str) -> None:
        self.collected.append(mark_id)
        self.due = [m for m in self.due if m.id != mark_id]

    async def record_collect_error(self, mark_id: str, error: str) -> None:
        self.errors.append((mark_id, error))


class TestRetentionTick:
    async def test_marks_before_delete_with_the_collection_grace(self):
        repo = FakeGcRepo(
            collections=[RetentionCollection("sentinel-2", 14, 7)],
            expired={"sentinel-2": ["item-1", "item-2"]},
        )
        result = await retention_tick(repo, batch_limit=100)
        assert result.expired_items == 2
        assert result.marks_created == 2
        assert repo.marks[0] == {
            "prefix": "assets/sentinel-2/item-1/",
            "collection_id": "sentinel-2",
            "item_id": "item-1",
            "reason": "retention",
            "grace_days": 7,
        }
        assert ("sentinel-2", "item-1") in repo.deleted_items

    async def test_archived_collection_expires_everything_as_archive(self):
        repo = FakeGcRepo(
            collections=[RetentionCollection("old-mission", None, 0, archived=True)],
            expired={"old-mission": ["a", "b", "c"]},
        )
        result = await retention_tick(repo, batch_limit=100)
        assert result.expired_items == 3
        assert {m["reason"] for m in repo.marks} == {"archive"}
        assert {m["grace_days"] for m in repo.marks} == {0}

    async def test_unconfigured_platform_deletes_nothing(self):
        repo = FakeGcRepo()
        result = await retention_tick(repo, batch_limit=100)
        assert result.expired_items == 0
        assert repo.marks == []

    async def test_failed_catalog_delete_still_leaves_the_mark(self):
        # Mark-first ordering: the bytes are scheduled even when pgstac is
        # unreachable this tick; the item delete is retried next tick.
        repo = FakeGcRepo(
            collections=[RetentionCollection("sentinel-2", 14, 7)],
            expired={"sentinel-2": ["item-1"]},
            delete_ok=False,
        )
        result = await retention_tick(repo, batch_limit=100)
        assert result.expired_items == 0
        assert len(repo.marks) == 1

    async def test_re_marking_is_idempotent(self):
        repo = FakeGcRepo(
            collections=[RetentionCollection("sentinel-2", 14, 7)],
            expired={"sentinel-2": ["item-1"]},
            delete_ok=False,  # item survives, so next tick re-lists it
        )
        await retention_tick(repo, batch_limit=100)
        result = await retention_tick(repo, batch_limit=100)
        assert len(repo.marks) == 1
        assert result.marks_created == 0


def _lister(prefix: str) -> list[str]:
    return [prefix + "a.tif"]


async def _collect(repo, swept=None, *, batch_limit=10, lister=_lister, deleter=None):
    """collect_tick with a one-object-per-prefix lister and a recording deleter."""

    def record(keys):
        if swept is not None:
            swept.extend(keys)
        return DeleteOutcome(deleted=tuple(keys), failed={})

    return await collect_tick(
        repo,
        list_keys_under=lister,
        delete_keys=deleter or record,
        batch_limit=batch_limit,
        list_concurrency=2,
    )


class TestCollectTick:
    def _repo(self, *marks):
        return FakeGcRepo(due=[DueMark(f"m{i}", f"assets/{c}/i{i}/", c) for i, c in marks])

    def _table(self, table):
        def list_keys_under(prefix: str) -> list[str]:
            if isinstance(table.get(prefix), Exception):
                raise table[prefix]
            return list(table.get(prefix, []))

        return list_keys_under

    async def test_deletes_in_per_collection_batches_and_stamps_collected(self):
        repo = self._repo((1, "c1"), (2, "c2"), (3, "c1"))
        listing = {
            "assets/c1/i1/": ["assets/c1/i1/a.tif", "assets/c1/i1/b.tif"],
            "assets/c2/i2/": ["assets/c2/i2/a.tif"],
            "assets/c1/i3/": ["assets/c1/i3/a.tif"],
        }
        calls: list[list[str]] = []

        def deleter(keys):
            calls.append(list(keys))
            return DeleteOutcome(deleted=tuple(keys), failed={})

        result = await _collect(repo, lister=self._table(listing), deleter=deleter)
        assert result.marks_seen == 3 and result.collected_marks == 3
        assert result.deleted_objects == 4 and result.errors == 0
        # two calls, one per collection, each within its own prefix
        assert len(calls) == 2
        for batch in calls:
            assert len({k.split("/")[1] for k in batch}) == 1
        assert sorted(repo.collected) == ["m1", "m2", "m3"]

    async def test_a_partial_delete_failure_keeps_only_the_affected_mark_open(self):
        repo = self._repo((1, "c1"), (2, "c1"))
        listing = {
            "assets/c1/i1/": ["assets/c1/i1/a.tif"],
            "assets/c1/i2/": ["assets/c1/i2/a.tif"],
        }

        def deleter(keys):
            return DeleteOutcome(
                deleted=tuple(k for k in keys if "i1" in k),
                failed={k: "AccessDenied: nope" for k in keys if "i2" in k},
            )

        result = await _collect(repo, lister=self._table(listing), deleter=deleter)
        assert result.collected_marks == 1 and result.errors == 1 and result.deleted_objects == 1
        assert repo.collected == ["m1"]
        assert repo.errors[0][0] == "m2" and "AccessDenied" in repo.errors[0][1]

    async def test_a_listing_error_keeps_that_mark_open_and_the_rest_proceed(self):
        repo = self._repo((1, "c1"), (2, "c1"))
        listing = {
            "assets/c1/i1/": RuntimeError("minio down"),
            "assets/c1/i2/": ["assets/c1/i2/a.tif"],
        }
        result = await _collect(repo, lister=self._table(listing))
        assert result.errors == 1 and result.collected_marks == 1
        assert repo.errors[0][0] == "m1" and "minio down" in repo.errors[0][1]
        assert repo.collected == ["m2"]

    async def test_a_raising_delete_call_keeps_the_whole_batch_open(self):
        repo = self._repo((1, "c1"), (2, "c1"))

        def deleter(keys):
            raise RuntimeError("bucket gone")

        result = await _collect(repo, deleter=deleter)
        assert result.collected_marks == 0 and result.errors == 2
        assert {e[0] for e in repo.errors} == {"m1", "m2"}

    async def test_empty_prefix_is_a_normal_zero(self):
        # Reference-mode items store no canonical bytes.
        repo = self._repo((1, "ref-coll"))
        result = await _collect(repo, lister=lambda prefix: [])
        assert result.collected_marks == 1 and result.deleted_objects == 0

    async def test_a_key_listed_by_two_marks_is_sent_once_and_fails_both(self):
        # An item mark nested under a whole-collection mark lists the same key.
        repo = FakeGcRepo(
            due=[DueMark("whole", "assets/c/", "c"), DueMark("item", "assets/c/i1/", "c")]
        )
        sent: list[str] = []

        def deleter(keys):
            sent.extend(keys)
            return DeleteOutcome(deleted=(), failed={k: "InternalError: x" for k in keys})

        result = await _collect(
            repo, lister=lambda prefix: ["assets/c/i1/a.tif"], deleter=deleter
        )
        assert sent == ["assets/c/i1/a.tif"]
        assert result.errors == 2 and {e[0] for e in repo.errors} == {"whole", "item"}

    async def test_a_mark_outside_its_collection_is_refused_before_any_listing(self):
        listed: list[str] = []

        def lister(prefix):
            listed.append(prefix)
            return []

        repo = FakeGcRepo(
            due=[
                DueMark("bad1", "assets/other/i1/", "c"),  # prefix under another collection
                DueMark("bad2", "/", "c"),  # unscoped
                DueMark("bad3", "assets/c/i3/"),  # no collection at all
                DueMark("ok", "assets/c/i4/", "c"),
            ]
        )
        result = await _collect(repo, lister=lister)
        assert listed == ["assets/c/i4/"]
        assert result.errors == 3 and result.collected_marks == 1
        assert {e[0] for e in repo.errors} == {"bad1", "bad2", "bad3"}
        assert repo.collected == ["ok"]

    async def test_a_stray_listing_is_an_error_and_deletes_nothing(self):
        repo = self._repo((1, "c1"))
        sent: list[str] = []
        result = await _collect(
            repo, sent, lister=lambda prefix: ["assets/c2/i9/z.tif"]
        )
        assert sent == [] and result.errors == 1 and repo.collected == []

    async def test_a_failing_error_recorder_cannot_escape_the_round(self):
        repo = self._repo((1, "c1"), (2, "c1"))

        async def boom(errors):
            raise RuntimeError("db gone")

        repo.record_collect_errors = boom  # type: ignore[method-assign]
        listing = {"assets/c1/i1/": RuntimeError("x"), "assets/c1/i2/": ["assets/c1/i2/a.tif"]}
        result = await _collect(repo, lister=self._table(listing))
        assert result.errors == 1 and repo.collected == ["m2"]


class TestDeletePrefixPrimitive:
    def test_refuses_unscoped_prefixes(self):
        with pytest.raises(ValueError):
            delete_prefix(object(), "bucket", "")
        with pytest.raises(ValueError):
            delete_prefix(object(), "bucket", "/")

    def test_item_prefix_shape(self):
        assert item_prefix("sentinel-2", "item-1") == "assets/sentinel-2/item-1/"

    def test_item_prefix_delegates_to_storage_keys(self):
        from pipeline.storage.keys import item_asset_prefix

        assert item_prefix("c", "i") == item_asset_prefix("c", "i")


# --- count cap (W-2) ------------------------------------------------------- #


def test_retention_collection_carries_the_count_cap():
    c = RetentionCollection(collection_id="c", retention_days=None, gc_grace_days=3, archived=False)
    assert c.retention_max_items is None


async def test_a_collection_with_only_a_count_cap_is_swept():
    """Before W-2 the sweep only visited collections with retention_days or
    archived, so a count-capped collection would never be looked at."""
    repo = FakeGcRepo(
        collections=[
            RetentionCollection(
                collection_id="c",
                retention_days=None,
                gc_grace_days=3,
                archived=False,
                retention_max_items=2,
            )
        ],
        expired={"c": ["old-1"]},
    )
    result = await retention_tick(repo, batch_limit=100)
    assert result.collections == 1
    assert result.expired_items == 1
    assert {m["reason"] for m in repo.marks} == {"retention"}


async def test_the_cap_is_passed_to_the_expired_query():
    repo = FakeGcRepo(
        collections=[
            RetentionCollection(
                collection_id="c",
                retention_days=7,
                gc_grace_days=3,
                archived=False,
                retention_max_items=24,
            )
        ],
        expired={"c": []},
    )
    await retention_tick(repo, batch_limit=100)
    assert repo.expired_calls == [("c", 7, 100, 24)]


async def test_archived_ignores_the_count_cap():
    """Archived means empty the collection; keeping the newest N would be the
    opposite of what the operator asked for (ADR 0009)."""
    repo = FakeGcRepo(
        collections=[
            RetentionCollection(
                collection_id="c",
                retention_days=None,
                gc_grace_days=3,
                archived=True,
                retention_max_items=None,
            )
        ],
        expired={"c": []},
    )
    await retention_tick(repo, batch_limit=100)
    assert repo.expired_calls == [("c", None, 100, None)]


# --- failures are surfaced, never swallowed (#223) --------------------------- #


class TestFailuresAreVisible:
    async def test_list_failure_is_counted_logged_once_and_others_still_swept(self, caplog):
        repo = FakeGcRepo(
            collections=[
                RetentionCollection("big", 14, 7),
                RetentionCollection("small", 14, 7),
            ],
            expired={"small": ["s1"]},
            list_raises={"big"},
        )
        with caplog.at_level("ERROR", logger="pipeline.gc.sweep"):
            result = await retention_tick(repo, batch_limit=100)
        assert result.failures == 1
        assert result.collections == 2
        assert result.expired_items == 1
        assert ("small", "s1") in repo.deleted_items
        recs = [r for r in caplog.records if "could not list" in r.message]
        assert len(recs) == 1  # logged exactly once, with the cause
        assert recs[0].collection_id == "big"
        assert recs[0].exc_info is not None
        assert "big" not in recs[0].getMessage()  # identifiers live in extra

    async def test_delete_failure_is_counted_logged_once_and_loop_continues(self, caplog):
        repo = FakeGcRepo(
            collections=[RetentionCollection("c", 14, 7)],
            expired={"c": ["bad", "good"]},
            delete_raises={"bad"},
        )
        with caplog.at_level("ERROR", logger="pipeline.gc.sweep"):
            result = await retention_tick(repo, batch_limit=100)
        assert result.failures == 1
        assert result.expired_items == 1
        assert repo.deleted_items == [("c", "good")]
        recs = [r for r in caplog.records if "delete a catalog item" in r.message]
        assert len(recs) == 1
        assert (recs[0].collection_id, recs[0].item_id) == ("c", "bad")

    async def test_connection_failure_is_logged_with_its_cause(self, caplog):
        # A pool checkout / connect error is raised outside the repo's own
        # try; the sweep must still log it (collection, cause) and count it.
        class ConnRepo(FakeGcRepo):
            async def list_expired_items(self, *a, **k):
                raise ConnectionRefusedError("pool: connection refused")

            async def delete_item(self, item_id, collection_id):
                raise ConnectionRefusedError("pool: connection refused")

        repo = ConnRepo(
            collections=[RetentionCollection("c", 14, 7), RetentionCollection("d", 14, 7)]
        )
        with caplog.at_level("ERROR", logger="pipeline.gc.sweep"):
            result = await retention_tick(repo, batch_limit=100)
        assert result.failures == 2
        recs = [r for r in caplog.records if "could not list" in r.message]
        assert {r.collection_id for r in recs} == {"c", "d"}
        assert all(r.exc_info and r.exc_info[0] is ConnectionRefusedError for r in recs)

    async def test_remark_failure_is_counted_and_the_tick_continues(self, caplog):
        class RemarkRepo(FakeGcRepo):
            calls = 0

            async def mark_asset_prefix(self, prefix, *a, **k):
                RemarkRepo.calls += 1
                if RemarkRepo.calls % 2 == 0:  # the post-delete re-mark
                    raise RuntimeError("db hiccup")
                return await super().mark_asset_prefix(prefix, *a, **k)

        repo = RemarkRepo(
            collections=[RetentionCollection("c", 14, 7)], expired={"c": ["i1", "i2"]}
        )
        with caplog.at_level("ERROR", logger="pipeline.gc.sweep"):
            result = await retention_tick(repo, batch_limit=100)
        assert result.failures == 2
        assert result.expired_items == 2  # i2 was still processed
        recs = [r for r in caplog.records if "re-mark" in r.message]
        assert {r.item_id for r in recs} == {"i1", "i2"}

    async def test_failure_increments_the_metric(self):
        from pipeline.metrics import GC_FAILURES

        before = GC_FAILURES.labels(stage="list_expired")._value.get()
        repo = FakeGcRepo(
            collections=[RetentionCollection("big", 14, 7)], list_raises={"big"}
        )
        await retention_tick(repo, batch_limit=100)
        assert GC_FAILURES.labels(stage="list_expired")._value.get() == before + 1

    async def test_failed_item_delete_never_leads_to_its_files_being_collected(self):
        repo = FakeGcRepo(
            collections=[RetentionCollection("c", 14, 0)],
            expired={"c": ["i1"]},
            delete_raises={"i1"},
            catalog={("c", "i1")},
        )
        await retention_tick(repo, batch_limit=100)
        assert len(repo.marks) == 1
        repo.due = [DueMark("m1", repo.marks[0]["prefix"], "c", "i1", overdue_seconds=3600)]
        swept: list[str] = []
        result = await _collect(repo, swept)
        assert swept == []
        assert repo.collected == []
        assert result.superseded == 1
        assert repo.superseded == [("m1", SUPERSEDED_NOTE)]

    async def test_a_later_delete_of_the_same_item_gets_a_fresh_mark(self):
        repo = FakeGcRepo(
            collections=[RetentionCollection("c", 14, 7)],
            expired={"c": ["i1"]},
            delete_raises={"i1"},
            catalog={("c", "i1")},
        )
        await retention_tick(repo, batch_limit=100)  # mark #1, delete fails
        repo.due = [DueMark("m1", repo.marks[0]["prefix"], "c", "i1", overdue_seconds=3600)]
        await _collect(repo)  # supersedes mark #1
        repo.delete_raises.clear()
        result = await retention_tick(repo, batch_limit=100)  # re-mark, delete ok
        assert result.marks_created == 1
        assert result.expired_items == 1
        assert len(repo.marks) == 2  # a fresh mark with the full grace
        assert repo.marks[1]["grace_days"] == 7

    async def test_item_deleted_between_check_and_supersede_keeps_the_mark_open(self):
        # The race: collector sees the item, retention's delete commits, then
        # the collector tries to close. The close must refuse (item gone), the
        # mark stays open, and its bytes are collected on the next tick.
        repo = FakeGcRepo(
            due=[DueMark("m1", "assets/c/i1/", "c", "i1", overdue_seconds=3600)],
            catalog={("c", "i1")},
        )
        repo.after_item_exists = lambda: repo.catalog.discard(("c", "i1"))
        swept: list[str] = []
        first = await _collect(repo, swept)
        assert first.superseded == 0 and repo.superseded == []
        assert swept == [] and [m.id for m in repo.due] == ["m1"]  # still open
        second = await _collect(repo, swept)
        assert swept == ["assets/c/i1/a.tif"] and second.collected_marks == 1

    async def test_retention_re_marks_after_a_delete_closed_the_mark_under_it(self):
        # A superseded (closed) mark during the sweep's own delete window must
        # not leave the item deleted with no open mark.
        repo = FakeGcRepo(
            collections=[RetentionCollection("c", 14, 7)],
            expired={"c": ["i1"]},
            catalog={("c", "i1")},
        )
        prefix = "assets/c/i1/"
        original_delete = repo.delete_item

        async def delete_then_collector_closes(item_id: str, coll: str) -> bool:
            ok = await original_delete(item_id, coll)
            repo.closed_prefixes.add(prefix)  # the collector closed it meanwhile
            return ok

        repo.delete_item = delete_then_collector_closes  # type: ignore[method-assign]
        result = await retention_tick(repo, batch_limit=100)
        assert result.expired_items == 1
        assert len(repo.marks) == 2  # a fresh OPEN mark replaced the closed one
        assert prefix not in repo.closed_prefixes

    async def test_young_mark_for_an_existing_item_is_left_alone(self):
        # The sweep may be between its mark and its delete (grace 0).
        repo = FakeGcRepo(
            due=[DueMark("m1", "assets/c/i1/", "c", "i1", overdue_seconds=5)],
            catalog={("c", "i1")},
        )
        swept: list[str] = []
        result = await _collect(repo, swept)
        assert swept == [] and repo.superseded == [] and repo.collected == []
        assert result.superseded == 0

    async def test_superseded_marks_do_not_starve_the_batch(self):
        old = [
            DueMark(f"h{i}", f"assets/c/h{i}/", "c", f"h{i}", overdue_seconds=3600)
            for i in range(3)
        ]
        good = [DueMark("g1", "assets/c/g1/", "c", "g1")]
        repo = FakeGcRepo(due=old + good, catalog={("c", f"h{i}") for i in range(3)})
        swept: list[str] = []
        await _collect(repo, swept, batch_limit=3)
        assert len(repo.superseded) == 3 and swept == []
        await _collect(repo, swept, batch_limit=3)
        assert swept == ["assets/c/g1/a.tif"]

    async def test_collects_once_the_item_is_really_gone(self):
        repo = FakeGcRepo(due=[DueMark("m1", "assets/c/i1/", "c", "i1")])  # not in catalog
        result = await _collect(repo)
        assert result.collected_marks == 1
        assert result.superseded == 0

    async def test_catalog_check_failure_keeps_the_mark_and_the_bytes(self):
        repo = FakeGcRepo(
            due=[DueMark("m1", "assets/c/i1/", "c", "i1", overdue_seconds=3600)],
            item_exists_raises=True,
        )
        swept: list[str] = []
        result = await _collect(repo, swept)
        assert swept == []
        assert result.errors == 1
        assert repo.collected == [] and repo.superseded == []

    async def test_a_catalog_check_failure_does_not_hold_up_collection_scoped_marks(self):
        repo = FakeGcRepo(
            due=[
                DueMark("m1", "assets/c/i1/", "c", "i1", overdue_seconds=3600),
                DueMark("m2", "assets/c/i2/", "c"),
            ],
            item_exists_raises=True,
        )
        result = await _collect(repo)
        assert result.errors == 1 and result.collected_marks == 1
        assert repo.collected == ["m2"] and repo.errors[0][0] == "m1"

    async def test_collection_scoped_marks_skip_the_item_check(self):
        repo = FakeGcRepo(due=[DueMark("m1", "assets/c/", "c", None)], item_exists_raises=True)
        result = await _collect(repo)
        assert result.collected_marks == 1


class TestJobsSurfaceFailure:
    async def _handlers(self, monkeypatch, repo):
        from pipeline.config import Settings
        from pipeline.jobs import gc as gc_job

        monkeypatch.setattr(gc_job, "PgGcRepo", lambda url: repo)
        found: dict = {}

        class Q:
            def register_periodic(self, fn, *, name, cron, timeout_seconds):
                found[name] = fn

        gc_job.register(Q(), Settings())
        return found

    async def test_retention_job_raises_after_sweeping_everything(self, monkeypatch):
        repo = FakeGcRepo(
            collections=[RetentionCollection("big", 14, 7), RetentionCollection("ok", 14, 7)],
            expired={"ok": ["x"]},
            list_raises={"big"},
        )
        handlers = await self._handlers(monkeypatch, repo)
        with pytest.raises(RuntimeError, match="1 failure"):
            await handlers["pipeline.retention_gc"](0)
        assert ("ok", "x") in repo.deleted_items


class TestCollectJob:
    def _register(self, monkeypatch, repo):
        from pipeline.config import Settings
        from pipeline.jobs import gc as gc_job

        monkeypatch.setattr(gc_job, "PgGcRepo", lambda url: repo)
        monkeypatch.setattr(gc_job, "build_platform_client", lambda s: object())
        monkeypatch.setattr(gc_job, "list_keys", lambda client, bucket, prefix: [prefix + "a.tif"])
        monkeypatch.setattr(
            gc_job,
            "delete_key_batch",
            lambda client, bucket, keys: DeleteOutcome(deleted=tuple(keys), failed={}),
        )
        found: dict = {}

        class Q:
            def register_periodic(self, fn, *, name, cron, timeout_seconds):
                found[name] = fn

        gc_job.register(Q(), Settings())
        return found["pipeline.asset_collect"]

    async def test_superseded_marks_do_not_fail_the_job(self, monkeypatch):
        repo = FakeGcRepo(
            due=[DueMark("h", "assets/c/h/", "c", "h", overdue_seconds=3600)],
            catalog={("c", "h")},
        )
        await self._register(monkeypatch, repo)(0)  # must not raise
        assert repo.superseded == [("h", SUPERSEDED_NOTE)]

    async def test_real_errors_fail_the_job(self, monkeypatch):
        repo = FakeGcRepo(
            due=[DueMark("h", "assets/c/h/", "c", "h", overdue_seconds=3600)],
            item_exists_raises=True,
        )
        with pytest.raises(RuntimeError, match="1 error"):
            await self._register(monkeypatch, repo)(0)


class TestPlanDeleteBatches:
    def _mark(self, i, coll="c1"):
        return DueMark(f"m{i}", f"assets/{coll}/i{i}/", coll)

    def test_groups_by_collection_and_never_spans_two(self):
        from pipeline.gc.sweep import plan_delete_batches

        listed = [
            (self._mark(1, "c1"), ["assets/c1/i1/a.tif", "assets/c1/i1/b.tif"]),
            (self._mark(2, "c2"), ["assets/c2/i2/a.tif"]),
            (self._mark(3, "c1"), ["assets/c1/i3/a.tif"]),
        ]
        batches, errors = plan_delete_batches(listed)
        assert errors == []
        assert {b.collection_id for b in batches} == {"c1", "c2"}
        for b in batches:
            assert all(k.startswith(f"assets/{b.collection_id}/") for k in b.keys)
        c1 = next(b for b in batches if b.collection_id == "c1")
        assert set(c1.mark_ids) == {"m1", "m3"}
        assert len(c1.keys) == 3

    def test_a_batch_never_spans_two_collections_even_when_batches_overflow(self):
        from pipeline.gc.sweep import MAX_DELETE_KEYS, plan_delete_batches

        listed = [
            (self._mark(1, "c1"), [f"assets/c1/i1/{n}.tif" for n in range(MAX_DELETE_KEYS - 1)]),
            (self._mark(2, "c2"), [f"assets/c2/i2/{n}.tif" for n in range(10)]),
            (self._mark(3, "c1"), [f"assets/c1/i3/{n}.tif" for n in range(10)]),
        ]
        batches, _ = plan_delete_batches(listed)
        for b in batches:
            assert len(b.keys) <= MAX_DELETE_KEYS
            assert {k.split("/")[1] for k in b.keys} == {b.collection_id}
        assert sum(len(b.keys) for b in batches) == MAX_DELETE_KEYS - 1 + 10 + 10

    def test_splits_at_the_delete_objects_limit(self):
        from pipeline.gc.sweep import MAX_DELETE_KEYS, plan_delete_batches

        keys = [f"assets/c1/i1/{n}.tif" for n in range(MAX_DELETE_KEYS + 5)]
        batches, _ = plan_delete_batches([(self._mark(1), keys)])
        assert [len(b.keys) for b in batches] == [MAX_DELETE_KEYS, 5]
        assert all(b.mark_ids == ("m1",) for b in batches)

    def test_a_key_outside_the_marks_collection_is_an_error_not_a_delete(self):
        from pipeline.gc.sweep import plan_delete_batches

        listed = [(self._mark(1, "c1"), ["assets/c1/i1/a.tif", "assets/c2/i9/z.tif"])]
        batches, errors = plan_delete_batches(listed)
        assert batches == []
        assert errors[0][0] == "m1"
        assert "assets/c2/i9/z.tif" in errors[0][1]

    def test_a_collection_prefix_lookalike_is_a_stray(self):
        from pipeline.gc.sweep import plan_delete_batches

        listed = [(self._mark(1, "c1"), ["assets/c10/i1/a.tif"])]
        batches, errors = plan_delete_batches(listed)
        assert batches == [] and len(errors) == 1

    def test_a_mark_with_no_keys_is_collectable_without_a_batch(self):
        from pipeline.gc.sweep import plan_delete_batches

        batches, errors = plan_delete_batches([(self._mark(1), [])])
        assert batches == [] and errors == []

    def test_a_duplicate_key_is_planned_once(self):
        from pipeline.gc.sweep import plan_delete_batches

        listed = [
            (DueMark("whole", "assets/c1/", "c1"), ["assets/c1/i1/a.tif"]),
            (self._mark(1), ["assets/c1/i1/a.tif"]),
        ]
        batches, _ = plan_delete_batches(listed)
        assert len(batches) == 1 and batches[0].keys == ("assets/c1/i1/a.tif",)
        assert set(batches[0].mark_ids) == {"whole", "m1"}
