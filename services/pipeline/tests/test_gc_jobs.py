"""M3-F: the collect job drains rounds until a short round, no progress, or the budget."""

from __future__ import annotations

import pytest

from pipeline.gc.sweep import CollectTickResult
from pipeline.jobs.gc import drain_collect_rounds


def _r(seen, collected, deleted=0, errors=0, superseded=0):
    return CollectTickResult(
        marks_seen=seen,
        collected_marks=collected,
        deleted_objects=deleted,
        errors=errors,
        superseded=superseded,
    )


@pytest.mark.asyncio
async def test_drains_until_a_short_round():
    rounds = iter([_r(10, 10, 15), _r(10, 9, 12, errors=1), _r(3, 3, 3)])

    async def one_round():
        return next(rounds)

    clock = iter([0.0, 1.0, 2.0, 3.0])
    total = await drain_collect_rounds(
        one_round, batch_limit=10, budget_seconds=240, monotonic=lambda: next(clock)
    )
    assert total.marks_seen == 23 and total.collected_marks == 22
    assert total.deleted_objects == 30 and total.errors == 1


@pytest.mark.asyncio
async def test_stops_when_the_budget_is_spent_even_if_rounds_are_full():
    calls = 0

    async def one_round():
        nonlocal calls
        calls += 1
        return _r(10, 10, 10)

    clock = iter([0.0, 100.0, 250.0, 400.0])
    total = await drain_collect_rounds(
        one_round, batch_limit=10, budget_seconds=240, monotonic=lambda: next(clock)
    )
    assert calls == 2  # the third round would start past the budget
    assert total.marks_seen == 20


@pytest.mark.asyncio
async def test_stops_when_a_full_round_resolves_nothing():
    # All ten claimed marks failed: the next round would claim the same ones.
    calls = 0

    async def one_round():
        nonlocal calls
        calls += 1
        return _r(10, 0, 0, errors=10)

    total = await drain_collect_rounds(
        one_round, batch_limit=10, budget_seconds=240, monotonic=lambda: 0.0
    )
    assert calls == 1 and total.errors == 10


@pytest.mark.asyncio
async def test_superseded_marks_count_as_progress():
    rounds = iter([_r(10, 0, superseded=10), _r(2, 2, 2)])

    async def one_round():
        return next(rounds)

    total = await drain_collect_rounds(
        one_round, batch_limit=10, budget_seconds=240, monotonic=lambda: 0.0
    )
    assert total.marks_seen == 12 and total.superseded == 10
