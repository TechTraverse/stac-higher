/**
 * #55: the `process_checks` vocabulary (the "Run once" test-run bridge,
 * ADR 0004), pinned by tests/contract-fixtures/process-check.json and
 * migration 022's CHECK. Client-safe (no server imports): the test-run card
 * reads it, and `storage.ts` types its rows with it. The pipeline's side is
 * `pipeline/process/checks.py`.
 */
export type ProcessCheckStatus = "pending" | "running" | "done" | "failed";

/** Every status, in fixture order. */
export const PROCESS_CHECK_STATUSES: readonly ProcessCheckStatus[] = [
  "pending",
  "running",
  "done",
  "failed",
];

/** The card stops polling at these; the pipeline never rewrites one. */
export const TERMINAL_CHECK_STATUSES: readonly ProcessCheckStatus[] = [
  "done",
  "failed",
];

/**
 * A finished check's `result`. A check whose test run reached a terminal
 * status carries all four keys; one that never got a run (expired, refused,
 * lost) carries `error` alone, plus `run_id` when known. A test run never
 * publishes: `output_items` counts what it produced, still in staging.
 */
export interface ProcessCheckResult {
  run_id?: string;
  run_status?: string;
  output_items?: number;
  error: string | null;
}
