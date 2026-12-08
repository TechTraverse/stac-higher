"""Retention sweeps for the unpartitioned history tables (M2-G, ADR 0012;
``staged_uploads`` added by P7-H).

``delivery_log`` and ``ingest_files`` carry natural UNIQUE keys the upsert
model depends on, ``connection_checks`` is a short-lived request bridge, and
``staged_uploads`` is a poll-verb target — none of them can (or should) be
time-partitioned (spec §6; Phase 7 §11), so they age out by sweep instead.
The rules are deliberately conservative:

- ``connection_checks``: rows older than the window are deleted outright
  (ephemeral test requests). Separately, a check stranded ``running`` whose
  connection was soft-deleted is flipped to ``failed`` regardless of age —
  the drain skips deleted connections, so nothing else will ever finish it
  (the fold-in noted in TODO's M1 carry-forwards).
- ``ingest_files``: only rows of SOFT-DELETED associations past the window.
  A live association keeps its whole ledger — it is the DISCOVER dedup
  source; pruning it would re-ingest files that still exist at the source.
- ``delivery_log``: rows of soft-deleted associations past the window, plus
  terminal rows (``delivered``/``dead``) past the window whose item no longer
  exists in pgstac (GC'd or manually deleted — the row is provenance for
  nothing). Non-terminal rows are live state and are never swept here.
- ``process_checks`` (#55): finished rows only (``done``/``failed``) whose
  verdict is older than the process-checks window — the "Run once" card polls
  a check for seconds, not days. ``pending``/``running`` rows belong to the
  drain (``jobs/process_checks.py``), which expires and fails them itself.
- ``staged_uploads`` (P7-H): TERMINAL rows only
  (``finalized``/``rejected``/``expired``) past the window — long past any
  client's poll and (for ``rejected``) far outside the push-rejection
  monitor's lookback. ``pending``/``finalizing`` rows are live state owned
  by the finalize sweep's TTL/stale clocks and are never touched here.

Everything is a repo seam so the rules unit-test against a fake; the Pg
methods are ``# pragma: no cover`` per repo convention.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass


@dataclass(frozen=True)
class HistorySweepResult:
    checks_deleted: int
    checks_failed_stranded: int
    ingest_files_deleted: int
    delivery_log_deleted: int
    staged_uploads_deleted: int
    process_checks_deleted: int = 0


class HistoryRepo(abc.ABC):
    @abc.abstractmethod
    async def delete_old_connection_checks(self, days: int) -> int: ...

    @abc.abstractmethod
    async def fail_stranded_checks(self) -> int:
        """``running`` checks whose connection is soft-deleted → ``failed``."""

    @abc.abstractmethod
    async def delete_dead_association_ingest_files(self, days: int) -> int: ...

    @abc.abstractmethod
    async def delete_dead_association_delivery_log(self, days: int) -> int: ...

    @abc.abstractmethod
    async def delete_itemless_terminal_deliveries(self, days: int) -> int:
        """Terminal rows past the window whose item is gone from pgstac.
        Returns 0 when pgstac is absent (unit/CI DBs)."""

    @abc.abstractmethod
    async def delete_old_process_checks(self, days: int) -> int:
        """``done``/``failed`` process checks whose verdict is older than the
        window (#55). Never a ``pending`` or ``running`` row."""

    @abc.abstractmethod
    async def delete_terminal_staged_uploads(self, days: int) -> int:
        """``finalized``/``rejected``/``expired`` staged-upload rows whose
        verdict is older than the window (P7-H). Live rows are never swept."""


async def history_tick(
    repo: HistoryRepo,
    *,
    checks_days: int,
    history_days: int,
    process_checks_days: int,
) -> HistorySweepResult:
    stranded = await repo.fail_stranded_checks()
    checks = await repo.delete_old_connection_checks(checks_days)
    ingest = await repo.delete_dead_association_ingest_files(history_days)
    deliveries = await repo.delete_dead_association_delivery_log(history_days)
    deliveries += await repo.delete_itemless_terminal_deliveries(history_days)
    staged = await repo.delete_terminal_staged_uploads(history_days)
    process_checks = await repo.delete_old_process_checks(process_checks_days)
    return HistorySweepResult(
        checks_deleted=checks,
        checks_failed_stranded=stranded,
        ingest_files_deleted=ingest,
        delivery_log_deleted=deliveries,
        staged_uploads_deleted=staged,
        process_checks_deleted=process_checks,
    )


@dataclass
class PgHistoryRepo(HistoryRepo):
    database_url: str

    async def _connect(self):  # pragma: no cover - thin pool wrapper
        # M3-B: a checkout from the process-wide pool, not a fresh backend.
        # `pool.connection()` is an async context manager with the same
        # commit-on-success / rollback-on-error semantics, so every
        # `async with await self._connect() as conn:` call site is unchanged.
        from pipeline.db.pool import get_async_pool

        return (await get_async_pool(self.database_url)).connection()

    async def _execute(self, sql: str, params: tuple) -> int:  # pragma: no cover
        async with await self._connect() as conn:
            cur = await conn.execute(sql, params)
            count = cur.rowcount or 0
            await conn.commit()
        return count

    async def delete_old_connection_checks(self, days: int) -> int:  # pragma: no cover
        return await self._execute(
            "DELETE FROM stac_higher.connection_checks"
            " WHERE requested_at < now() - make_interval(days => %s)",
            (days,),
        )

    async def fail_stranded_checks(self) -> int:  # pragma: no cover
        return await self._execute(
            "UPDATE stac_higher.connection_checks ck"
            " SET status = 'failed', finished_at = now(),"
            "     result = jsonb_build_object('ok', false,"
            "       'message', 'connection deleted while check was running')"
            " FROM stac_higher.connections c"
            " WHERE c.id = ck.connection_id AND c.deleted_at IS NOT NULL"
            " AND ck.status IN ('pending','running')",
            (),
        )

    async def delete_old_process_checks(self, days: int) -> int:  # pragma: no cover
        return await self._execute(
            "DELETE FROM stac_higher.process_checks"
            " WHERE status IN ('done', 'failed')"
            " AND coalesce(finished_at, requested_at)"
            "     < now() - make_interval(days => %s)",
            (days,),
        )

    async def delete_dead_association_ingest_files(  # pragma: no cover
        self, days: int
    ) -> int:
        return await self._execute(
            "DELETE FROM stac_higher.ingest_files f"
            " USING stac_higher.collection_connections cc"
            " WHERE cc.id = f.association_id"
            " AND cc.deleted_at IS NOT NULL"
            " AND cc.deleted_at < now() - make_interval(days => %s)",
            (days,),
        )

    async def delete_dead_association_delivery_log(  # pragma: no cover
        self, days: int
    ) -> int:
        return await self._execute(
            "DELETE FROM stac_higher.delivery_log d"
            " USING stac_higher.collection_connections cc"
            " WHERE cc.id = d.association_id"
            " AND cc.deleted_at IS NOT NULL"
            " AND cc.deleted_at < now() - make_interval(days => %s)",
            (days,),
        )

    async def delete_itemless_terminal_deliveries(  # pragma: no cover
        self, days: int
    ) -> int:
        async with await self._connect() as conn:
            try:
                cur = await conn.execute(
                    "DELETE FROM stac_higher.delivery_log d"
                    " USING stac_higher.collection_connections cc"
                    " WHERE cc.id = d.association_id"
                    " AND d.status IN ('delivered','dead')"
                    " AND COALESCE(d.delivered_at, d.updated_at)"
                    "     < now() - make_interval(days => %s)"
                    " AND NOT EXISTS ("
                    "   SELECT 1 FROM pgstac.items i"
                    "   WHERE i.id = d.item_id AND i.collection = cc.collection_id)",
                    (days,),
                )
                count = cur.rowcount or 0
                await conn.commit()
            except Exception:
                await conn.rollback()
                return 0  # pgstac absent — skip this prong
        return count

    async def delete_terminal_staged_uploads(  # pragma: no cover
        self, days: int
    ) -> int:
        # Every terminal transition stamps finalized_at; COALESCE to
        # created_at guards hand-written rows so nothing lingers forever.
        return await self._execute(
            "DELETE FROM stac_higher.staged_uploads"
            " WHERE status IN ('finalized','rejected','expired')"
            " AND COALESCE(finalized_at, created_at)"
            "     < now() - make_interval(days => %s)",
            (days,),
        )
