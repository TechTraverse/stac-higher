# Plan: a failed cube-append recording must not stall dispatching

Tracking: #262

## Problem
In `dispatch_once` (`services/pipeline/src/pipeline/dispatcher/loop.py`) the
post-loop cube step (`record_appends`, then the sink wake) is not guarded. Any
error escapes, so the claim is neither marked processed nor released, the
attempt count never rises (`claim_pending_events` counts it only on release),
and the batch is re-claimed after the claim window, failing the same way.
Reproduced with `FakeCubeRepo.record_error_exc`: the existing test
`test_a_ledger_insert_failure_leaves_the_claim_for_a_redrive` encoded the
escape.

## Design (follows #253, no new mechanism)
- The cube step becomes a guarded part of the events that fed it. Each event's
  merge into the claim's batches moves from inside the loop to after the cube
  step, so a failed cube step can still defer its events whole and leave no
  partial work (deliveries/process runs are not sent twice on retry).
- Permanent schema errors (`_is_permanent_schema_error`): same as #253's lookup
  rule. The cube part is skipped at once, other parts dispatch, events are
  marked done; one error log per batch with `sqlstate` and `affected_events`
  in `extra`, counter `pipeline_dispatch_dropped_parts_total{part=cube_appends,
  reason=permanent}` per event.
- Any other error (including the sink wake failing) is temporary: the events
  that contributed cube entries are deferred whole (released, attempt counted)
  while `dispatch_attempts < MAX_VISIBILITY_ATTEMPTS`; at the cap the final
  handling dispatches their other parts, drops the cube part, logs it with
  traceback and counts `reason=final_handling`.
- Events that fed no cube entry are never affected by the cube step.
- Idempotency: `record_appends` is ON CONFLICT DO NOTHING and the wake is
  coalesced, so a retry after a partial success (rows written, wake failed)
  records nothing twice.

## Tests (`services/pipeline/tests/test_dispatch_cubes.py`)
Permanent error with another collection in the batch; temporary error then
recovery; persistent error to the cap; wake failure then idempotent retry.
Replaces the test that asserted the escape.
