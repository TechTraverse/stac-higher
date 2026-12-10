# #225: deliveries for deleted items settle after one attempt

Tracking: #225

## Verified on main (b54babc)

`deliver` (`services/pipeline/src/pipeline/jobs/dispatch.py`, `_deliver_entry`)
returns early when `get_item` is `None` or no asset keys remain. Both happen
after `pre_record` (row `pending`, `attempts = 0`) and before
`deliver_item` (the only place `mark_delivering` runs). So the row stays
`pending`; `sweep_stalled_deliveries` flips it to `failed` + due after
`DELIVERY_STALL_SECONDS`; `requeue_for_retry` sets it `pending`; repeat.
`attempts` never moves, so `max_attempts` never dead-letters it.
Reproduced with the fakes (`tests/test_delivery_gone_items.py`).

## Decision: status and reason

- `delivery_log.status` has a DB CHECK
  (`pending|delivering|delivered|failed|dead`, migration 008). A new
  `skipped` status needs a migration, whose number is reserved on an issue,
  so it is out of scope here.
- `dead` raises the `delivery_dead` alert (`flow/monitor.py`,
  `list_dead_delivery_counts`) and offers redelivery: a false alarm for
  retention-deleted items. `delivered` would trip the `on_update: ignore`
  gate for a re-created item and pollutes bytes/latency.
- Chosen: `failed` with `next_attempt_at = NULL` and `attempts = 1`. Neither
  sweep selects it (the stall sweep takes `pending|delivering`, the retry
  sweep needs `next_attempt_at IS NOT NULL`); no alert counts it; a NEW event
  for the item still restarts the row (`upsert_pending` resets settled rows).
  The reason is a stable prefix in `error`: `skipped: item_not_found` or
  `skipped: no_matching_files`.

## Temporary vs permanent

Items are written complete (assets included) before their outbox event;
a later asset change is a new event and restarts the row. A re-derived key
set that is empty means the item no longer has matching files. Both cases
are final for the sweeps. A DB error in `get_item` raises and is untouched
(queue retry, then stall sweep).

## Steps

1. Tests first (`test_delivery_gone_items.py`): deleted item, no matching
   files, new event restarts, delivered row untouched, transient error
   still retries.
2. In `_deliver_entry`, settle only the pre-recorded row that is still
   `pending`: `mark_delivering` then `mark_failed(next_attempt_at=None)`
   with the reason; structured `extra` log; leave the #221 early return
   (missing key) and #42 untouched.
3. Gates: pytest, ruff, `npm run verify`.
