"""M2-F retention & collection ticks (spec §5, ADR 0011)."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from pipeline.gc.repo import DueMark, GcRepo, RetentionCollection
from pipeline.gc.sweep import collect_tick, item_prefix, retention_tick
from pipeline.storage.platform import delete_prefix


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
    #: mark id -> seconds it was deferred by (fake clock: deferred marks drop
    #: out of list_due_marks until ``now`` passes their new time)
    deferred: dict[str, int] = field(default_factory=dict)
    now: float = 0.0
    not_before: dict[str, float] = field(default_factory=dict)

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
        if any(m["prefix"] == prefix for m in self.marks):
            return False  # open-key unique index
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
        return (collection_id, item_id) in self.catalog

    async def list_due_marks(self, limit: int) -> list[DueMark]:
        ready = [m for m in self.due if self.not_before.get(m.id, 0.0) <= self.now]
        return ready[:limit]

    async def defer_mark(self, mark_id: str, delay_seconds: int, error: str) -> None:
        self.deferred[mark_id] = delay_seconds
        self.not_before[mark_id] = self.now + delay_seconds
        self.errors.append((mark_id, error))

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


class TestCollectTick:
    async def test_deletes_prefix_and_stamps_collected(self):
        repo = FakeGcRepo(due=[DueMark("m1", "assets/sentinel-2/item-1/")])
        swept: list[str] = []

        def deleter(prefix: str) -> int:
            swept.append(prefix)
            return 3

        result = await collect_tick(repo, deleter, batch_limit=10)
        assert swept == ["assets/sentinel-2/item-1/"]
        assert result.deleted_objects == 3
        assert repo.collected == ["m1"]

    async def test_empty_prefix_is_a_normal_zero(self):
        # Reference-mode items store no canonical bytes.
        repo = FakeGcRepo(due=[DueMark("m1", "assets/ref-coll/item-1/")])
        result = await collect_tick(repo, lambda prefix: 0, batch_limit=10)
        assert result.collected_marks == 1
        assert result.deleted_objects == 0

    async def test_storage_error_keeps_the_mark_open(self):
        repo = FakeGcRepo(
            due=[
                DueMark("m1", "assets/c/i1/"),
                DueMark("m2", "assets/c/i2/"),
            ]
        )

        def deleter(prefix: str) -> int:
            if prefix.endswith("i1/"):
                raise RuntimeError("minio down")
            return 1

        result = await collect_tick(repo, deleter, batch_limit=10)
        assert result.errors == 1
        assert result.collected_marks == 1
        assert repo.errors[0][0] == "m1"
        assert "minio down" in repo.errors[0][1]
        assert repo.collected == ["m2"]


class TestDeletePrefixPrimitive:
    def test_refuses_unscoped_prefixes(self):
        with pytest.raises(ValueError):
            delete_prefix(object(), "bucket", "")
        with pytest.raises(ValueError):
            delete_prefix(object(), "bucket", "/")

    def test_item_prefix_shape(self):
        assert item_prefix("sentinel-2", "item-1") == "assets/sentinel-2/item-1/"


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
    async def test_list_failure_is_logged_counted_and_others_still_swept(self, caplog):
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
        rec = next(r for r in caplog.records if "could not list" in r.message)
        assert rec.collection_id == "big"
        assert "big" not in rec.getMessage()  # identifiers live in extra

    async def test_delete_failure_is_logged_counted_and_loop_continues(self, caplog):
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
        rec = next(r for r in caplog.records if "delete a catalog item" in r.message)
        assert (rec.collection_id, rec.item_id) == ("c", "bad")

    async def test_failure_increments_the_metric(self):
        from pipeline.metrics import GC_FAILURES

        before = GC_FAILURES.labels(stage="list_expired")._value.get()
        repo = FakeGcRepo(
            collections=[RetentionCollection("big", 14, 7)], list_raises={"big"}
        )
        await retention_tick(repo, batch_limit=100)
        assert GC_FAILURES.labels(stage="list_expired")._value.get() == before + 1

    async def test_failed_item_delete_never_leads_to_its_files_being_collected(self):
        # Full sequence with grace already elapsed: mark, failed delete, collect.
        repo = FakeGcRepo(
            collections=[RetentionCollection("c", 14, 0)],
            expired={"c": ["i1"]},
            delete_raises={"i1"},
            catalog={("c", "i1")},
        )
        await retention_tick(repo, batch_limit=100)
        assert len(repo.marks) == 1
        repo.due = [DueMark("m1", repo.marks[0]["prefix"], "c", "i1")]
        swept: list[str] = []

        def deleter(prefix: str) -> int:
            swept.append(prefix)
            return 1

        result = await collect_tick(repo, deleter, batch_limit=10)
        assert swept == []
        assert repo.collected == []
        assert result.held == 1
        assert repo.errors[0][0] == "m1"

    async def test_collects_once_the_item_is_really_gone(self):
        repo = FakeGcRepo(due=[DueMark("m1", "assets/c/i1/", "c", "i1")])  # not in catalog
        result = await collect_tick(repo, lambda p: 2, batch_limit=10)
        assert result.collected_marks == 1
        assert result.held == 0

    async def test_catalog_check_failure_holds_the_mark(self):
        repo = FakeGcRepo(
            due=[DueMark("m1", "assets/c/i1/", "c", "i1")], item_exists_raises=True
        )
        swept: list[str] = []
        result = await collect_tick(
            repo, lambda p: swept.append(p) or 1, batch_limit=10
        )
        assert swept == []
        assert result.errors == 1
        assert repo.collected == []

    async def test_collection_scoped_marks_skip_the_item_check(self):
        repo = FakeGcRepo(due=[DueMark("m1", "assets/c/", "c", None)], item_exists_raises=True)
        result = await collect_tick(repo, lambda p: 1, batch_limit=10)
        assert result.collected_marks == 1


class TestJobsSurfaceFailure:
    async def _handlers(self, monkeypatch, repo):
        from pipeline.config import Settings
        from pipeline.jobs import gc as gc_job

        monkeypatch.setattr(gc_job, "PgGcRepo", lambda url: repo)
        found: dict = {}

        class Q:
            def register_periodic(self, fn, *, name, cron):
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


class TestHeldMarksDoNotStarve:
    async def test_held_marks_at_the_front_do_not_block_the_rest(self):
        held = [DueMark(f"h{i}", f"assets/c/h{i}/", "c", f"h{i}") for i in range(3)]
        good = [DueMark("g1", "assets/c/g1/", "c", "g1")]
        repo = FakeGcRepo(due=held + good, catalog={("c", f"h{i}") for i in range(3)})
        swept: list[str] = []

        def deleter(prefix: str) -> int:
            swept.append(prefix)
            return 1

        first = await collect_tick(repo, deleter, batch_limit=3)
        assert first.held == 3 and swept == []
        assert set(repo.deferred) == {"h0", "h1", "h2"}

        # next tick: the held marks are not re-examined, the good one goes
        second = await collect_tick(repo, deleter, batch_limit=3)
        assert second.held == 0
        assert swept == ["assets/c/g1/"]

        # after the back-off elapses they are looked at again
        repo.now += 3601
        third = await collect_tick(repo, deleter, batch_limit=3)
        assert third.held == 3

    async def test_collect_job_does_not_raise_for_held_marks(self, monkeypatch):
        from pipeline.jobs import gc as gc_job

        repo = FakeGcRepo(
            due=[DueMark("h", "assets/c/h/", "c", "h")], catalog={("c", "h")}
        )
        monkeypatch.setattr(gc_job, "PgGcRepo", lambda url: repo)
        monkeypatch.setattr(gc_job, "build_platform_client", lambda s: object())
        found: dict = {}

        class Q:
            def register_periodic(self, fn, *, name, cron):
                found[name] = fn

        from pipeline.config import Settings

        gc_job.register(Q(), Settings())
        await found["pipeline.asset_collect"](0)  # must not raise
        assert repo.deferred == {"h": 3600}
