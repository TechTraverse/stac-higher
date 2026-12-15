# #256 · Show who requested a test run on the run it produced — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Tracking:** GitHub #256 (follow-up to #55, risk-review item 9c).

**Goal:** In `GET /api/processes/[id]/runs` and in the runs list on `/processes/[id]`, a test run carries who clicked **Run once** (`requested_by`), and the run row marks it as a test run and names the requester. Triggered and cron runs carry `requested_by: null`.

**Architecture:** No migration and no pipeline change. The app's run read path (`app/src/lib/processes/storage.ts`) looks the requester up from `stac_higher.process_checks`, which the #55 drain already links to the run (`process_checks.run_id`). Every statement that returns an `ApiProcessRun` (list, get, cancel, re-run) adds the same scalar subquery, so the API shape is the same everywhere. `RunRow` (`app/src/components/processes/ProcessDetailPage.tsx`) relabels the existing `test` badge to **Test run** and adds "requested by …" to the row's detail line: **you** when the requester is the viewer, otherwise the stored subject id.

**Tech Stack:** TypeScript, Astro API routes, React 19 + shadcn `Badge` from `@stac-higher/shared`, vitest + Testing Library.

**Spec:** `docs/superpowers/specs/2026-08-29-phase9-processes-design.md` §4 (test runs through the `process_checks` bridge); ADR 0004 (request-table bridge); the #55 plan `docs/superpowers/plans/2026-12-02-issue-55-process-check-drain.md` (D3: attach the run; D4: a re-run does not reopen its check).

## Decisions

### D1 · Read path, not a column (option a), with reasons

The issue offers (a) a lookup into `process_checks` on the read path, or (b) a `process_runs.requested_by` column written by the drain. **This plan takes (a).** I looked for a concrete reason it is wrong and found none:

- **One value per run is guaranteed.** `process_checks.run_id` has no unique index (`app/src/lib/db/migrate.ts`, the `process_checks` DDL), so a plain `LEFT JOIN` could in principle return a run twice. The plan uses a **scalar subquery with `ORDER BY c.requested_at LIMIT 1`**, which yields exactly one value per run whatever the data. In practice the link is 1:1 anyway. The drain attaches only the run `trigger_run` just created (`jobs/process_checks.py` `_start_one`). A test run never coalesces (`repo.py` `enqueue_run_detailed`: coalescing only when `source_id is not None and not is_test`). The requeue path never folds a test run into another (`repo.py`: the slot-holder lookup is skipped when `is_test`). So the `LIMIT 1` is a guard that does not fire.
- **It is cheap on the list query's shape.** `listRuns` reads one process's runs by `process_runs_process_created_idx` with `LIMIT` ≤ 200 (default 50). The subquery runs once per returned row and filters `c.process_id = r.process_id AND c.run_id = r.id`. The `process_id` predicate lets the existing `process_checks_process_idx (process_id, requested_at DESC)` serve it, so no index on `run_id` is needed (one would need a migration). `process_checks` holds human clicks, bounded by the rate ceiling and pruned after 30 days, so each probe reads a handful of rows.
- **(b) costs more than it buys now.** It needs a reserved migration number (none is reserved), a drain change plus pytest, and a decision on backfilling existing test runs. It can still be added later as a pure addition (the drain writes the column, and the read path does `coalesce(column, subquery)`). Nothing in (a) would need undoing.

**What (a) gives up, stated plainly:** the requester lives exactly as long as the finished `process_checks` row. The hourly history sweep deletes `done`/`failed` checks older than `PROCESS_CHECKS_RETENTION_DAYS` (default 30, `services/pipeline/src/pipeline/history/sweep.py` `delete_old_process_checks`). After that the run still shows the **Test run** badge, because `is_test` is on the run row, but it no longer says who asked: `requested_by` is `null` and the row shows no requester. The audit log still has the `test` entry on the process, with its actor and time (append-only, kept indefinitely). That entry does not name the run. The same applies when a check never got a run attached (the lost leg fails it) or the drain's attach raised. Task 6 documents this in `docs/processes.md` and records it as an accepted limitation in `docs/ISSUES.md`.

### D2 · What `requested_by` holds, and how it is shown

`POST /api/processes/[id]/test` stores `loaded.identity.sub` (`app/src/pages/api/processes/[id]/test.ts` → `insertProcessCheck(…, loaded.identity.sub)`). That is the canonical **subject id** (`CanonicalIdentity.sub`, `app/src/lib/auth/types.ts`). It is not an email or a display name. Under OIDC it is whatever the claims mapping resolves for `sub`, which on the compose Keycloak is a UUID. Under dev bypass it is `dev-user` (`DEFAULT_BYPASS_IDENTITY`, `app/src/lib/auth/config.ts`). It is the same value as `audit_log.actor` (`app/src/lib/authz/guard.ts`), `processes.created_by` and `process_revisions.created_by`.

How the UI renders identities today: the only place is `UserMenu.tsx`, which shows the **live** identity as `name ?? email ?? sub`. No stored identity (`created_by`, `actor`) is rendered anywhere, and there is no user directory to turn a stored `sub` into a name. So the run row follows the only rule that applies to a bare `sub`:

- requester equals the viewer's `sub` (from `useAuthMe()`, already used on this page by `useCanMutate`): **requested by you**, with the `sub` as the tooltip.
- otherwise: **requested by `<sub>`**, in the `tech` (mono) class the page already uses for ids (`process.id`), with `break-all` so a long UUID wraps, and the `sub` as the tooltip.

Showing a name for other users would mean storing `name`/`email` at request time, which needs a column and a migration. That is out of scope here; it is listed as an open question below.

### D3 · Authorization: no new exposure

`GET /api/processes/[id]/runs` goes through `loadVisibleProcess(locals.auth, id, false)`: authenticated, a member or higher of the owning group (or admin), and a process outside the caller's groups is a 404. That audience already receives the same `sub` values today:

- `GET /api/processes/[id]` → `created_by` (`toApiProcess`).
- `GET /api/processes/[id]/revisions` → each revision's `created_by`.
- `GET /api/processes/[id]/checks/[checkId]` → the check's `requested_by` (the same value, for the same process).

The audit log viewer (`GET /api/audit`) is operator-only, but it exposes cross-resource history and `actor_groups`. A run's requester, scoped to one process the caller can already see, is the same class of data as `created_by`. No route, gate or `permissions.ts` change is needed.

### D4 · Every `ApiProcessRun` statement carries it; `RUN_COLUMNS` stays bare

`cancelRun` builds its column list by splitting `RUN_COLUMNS` on commas (the comment at `storage.ts` `RUN_COLUMNS` forbids expressions there). The requester therefore comes from a separate fragment, `requesterColumn(run)`, appended in four statements: `listRuns` and `getRun` (alias `r`), `cancelRun`'s final `SELECT … FROM upd` (alias `upd`), and `rerunRun`'s `RETURNING` (the unaliased target, `process_runs`). Cancel and re-run responses then report the same `requested_by` the list does, rather than a `null` that contradicts it. `toApiRun` maps a missing value to `null`, never `undefined`.

### D5 · A re-run keeps the original requester

A dead or cancelled test run that an operator re-runs is the same row (`rerunRun` flips it back to `queued`). The check still points at it, and the #55 plan's D4 already says a re-run does not reopen its check. So the row keeps naming whoever clicked **Run once**, not whoever re-ran it. The re-run has its own audit row (`rerun`). The docs say so.

### D6 · No contract fixture, no pipeline change

`ApiProcessRun` is read only by the app. The pipeline never consumes it, and the status vocabulary (`process-run-status.json`) does not change. The `backend-invariants` fixture rule does not apply. `services/pipeline/` is untouched, so pytest and ruff are not gates for this issue.

## Global Constraints

- Work in the worktree `.claude/worktrees/issue-256-test-run-requester` on `feat/issue-256-test-run-requester`. Do not commit the stray `package-lock.json` diff that `npm install` may leave (restore it with `git checkout -- package-lock.json` unless a dependency actually changed; none does here).
- Never edit `app/src/components/ui/` or `packages/shared/src/components/ui/`. `Badge` comes from `@stac-higher/shared`.
- The pipeline is untouched (D6). No DDL and no migration.
- Commits `#256: <what>` with the trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Gate: `npm run verify` from the worktree root. The Astro `PostToolUse` hook runs `astro check` after each `.ts`/`.tsx` edit; fix what it reports before moving on.
- Teammate constraint: verify only. No dev server, no Docker, no e2e, no push. Task 8 is lead-only.

## Tasks

### Task 1 · Storage: failing tests for the requester on every run statement

**Files:** `app/src/__tests__/processes-storage.test.ts`

- [ ] Widen the import on line 14 to:

```ts
import {
  cancelRun,
  getRun,
  listRuns,
  rerunRun,
  RunAlreadyQueuedError,
  toApiRun,
} from "@/lib/processes/storage";
```

- [ ] Append this block at the end of the file:

```ts
describe("the run read path names a test run's requester (#256)", () => {
  const dbRow = (over: Record<string, unknown> = {}) => ({
    id: RUN_ID, process_id: PROCESS_ID, revision_id: "r", source_id: null,
    status: "succeeded", attempts: 1, input_items: [], output_items: [],
    log_ref: null, error: null, rate_deferred_until: null, is_test: true,
    created_at: "2026-12-10T00:00:00Z", started_at: null, finished_at: null,
    phase: null, phase_detail: null, cancel_requested_at: null,
    requested_by: "kc-alice",
    ...over,
  });

  it("listRuns reads the requester from process_checks, one value per run", async () => {
    mockQuery.mockResolvedValueOnce({
      rows: [dbRow(), dbRow({ id: "run-2", is_test: false, requested_by: null })],
    } as never);
    const runs = await listRuns(PROCESS_ID, 50);
    const [sql, params] = mockQuery.mock.calls[0];
    expect(String(sql)).toContain("FROM stac_higher.process_checks c");
    // The process_id predicate is what lets process_checks_process_idx serve
    // the lookup; there is no index on run_id.
    expect(String(sql)).toContain("c.process_id = r.process_id");
    expect(String(sql)).toContain("c.run_id = r.id");
    // A scalar subquery, never a join: run_id is not unique, and a join
    // could return a run twice.
    expect(String(sql)).toContain("LIMIT 1) AS requested_by");
    expect(String(sql)).not.toMatch(/JOIN\s+stac_higher\.process_checks/);
    expect(params).toEqual([PROCESS_ID, 50]);
    expect(runs.map((run) => [run.is_test, run.requested_by])).toEqual([
      [true, "kc-alice"],
      [false, null],
    ]);
  });

  it("a test run whose request was pruned is still a test run, with no requester", async () => {
    mockQuery.mockResolvedValueOnce({ rows: [dbRow({ requested_by: null })] } as never);
    const [run] = await listRuns(PROCESS_ID);
    expect(run.is_test).toBe(true);
    expect(run.requested_by).toBeNull();
  });

  it("getRun returns the requester too", async () => {
    mockQuery.mockResolvedValueOnce({ rows: [dbRow()] } as never);
    expect((await getRun(PROCESS_ID, RUN_ID))?.requested_by).toBe("kc-alice");
    expect(String(mockQuery.mock.calls[0][0])).toContain("c.run_id = r.id");
  });

  it("cancelRun returns the requester in the same single statement", async () => {
    mockQuery.mockResolvedValueOnce({
      rows: [{ ...dbRow({ status: "cancelled" }), prior_status: "queued" }],
    } as never);
    const result = await cancelRun(PROCESS_ID, RUN_ID);
    expect(mockQuery).toHaveBeenCalledTimes(1);
    expect(String(mockQuery.mock.calls[0][0])).toContain("c.run_id = upd.id");
    expect(result?.run.requested_by).toBe("kc-alice");
  });

  it("rerunRun returns the requester of the original test request", async () => {
    mockQuery.mockResolvedValueOnce({ rows: [dbRow({ status: "queued" })] } as never);
    expect((await rerunRun(PROCESS_ID, RUN_ID))?.requested_by).toBe("kc-alice");
    expect(String(mockQuery.mock.calls[0][0])).toContain("c.run_id = process_runs.id");
  });

  it("maps a row without the column to null, never undefined", () => {
    const row: Record<string, unknown> = dbRow();
    delete row.requested_by;
    expect(toApiRun(row as never).requested_by).toBeNull();
  });
});
```

- [ ] Run `cd app && npx vitest run src/__tests__/processes-storage.test.ts`. Expected: the six new tests **fail**. The SQL has no `process_checks` and `requested_by` is `undefined`. The existing K-4 tests still pass.

### Task 2 · Storage: implement the lookup

**Files:** `app/src/lib/processes/storage.ts`

- [ ] Directly after the `RUN_COLUMNS` constant, add:

```ts
/**
 * #256: who asked for a TEST run, as the select-list expression
 * `… AS requested_by` for the `process_runs` row named `run`.
 *
 * The #55 drain links a `process_checks` row to the run it started
 * (`run_id`); a triggered or cron run has no such row, so this is NULL for
 * it. It is also NULL once the finished check is pruned
 * (PROCESS_CHECKS_RETENTION_DAYS, default 30): the run still reads as a test
 * run through `is_test`, it just no longer says who asked
 * (docs/processes.md "Test runs").
 *
 * A scalar subquery rather than a LEFT JOIN: `run_id` has no unique index,
 * so a join could return a run twice. The drain only attaches a run it has
 * just created (test runs never coalesce or fold), so the ORDER BY is a
 * tiebreak that does not fire. `c.process_id = …` lets
 * `process_checks_process_idx` serve the lookup; there is no index on
 * `run_id`, and adding one would need a migration.
 *
 * Kept out of RUN_COLUMNS on purpose: cancelRun splits that list into bare
 * column names.
 */
function requesterColumn(run: "r" | "upd" | "process_runs"): string {
  return `(SELECT c.requested_by FROM stac_higher.process_checks c
            WHERE c.process_id = ${run}.process_id AND c.run_id = ${run}.id
            ORDER BY c.requested_at LIMIT 1) AS requested_by`;
}
```

- [ ] `interface RunRow`: add, after `cancel_requested_at`:

```ts
  /** #256: present on every statement that appends `requesterColumn`. */
  requested_by?: string | null;
```

- [ ] `interface ApiProcessRun`: add, after `cancel_requested_at`:

```ts
  /** #256: the subject id (`sub`) of whoever clicked *Run once*, for a test
   * run whose request is still kept. Null for triggered and cron runs, and
   * once the finished request is pruned (PROCESS_CHECKS_RETENTION_DAYS). */
  requested_by: string | null;
```

- [ ] `toApiRun`: add, after `cancel_requested_at`:

```ts
    requested_by: row.requested_by ?? null,
```

- [ ] `listRuns`: replace the query text with:

```ts
    `SELECT ${RUN_COLUMNS}, ${requesterColumn("r")}
       FROM stac_higher.process_runs r
      WHERE r.process_id = $1
      ORDER BY r.created_at DESC
      LIMIT $2`,
```

- [ ] `getRun`: replace the query text with:

```ts
    `SELECT ${RUN_COLUMNS}, ${requesterColumn("r")}
       FROM stac_higher.process_runs r
      WHERE r.id = $1 AND r.process_id = $2`,
```

- [ ] `cancelRun`: change only the final select of the statement to:

```ts
     SELECT ${columns}, upd.prior_status, ${requesterColumn("upd")},
            pg_notify('${PROCESS_RUN_CANCEL_CHANNEL}', '')
       FROM upd`,
```

(`upd` is `RETURNING r.*, t.prior_status`, so `upd.id` and `upd.process_id` exist. It stays one statement.)

- [ ] `rerunRun`: change the `RETURNING` line to:

```ts
        RETURNING ${RUN_COLUMNS}, ${requesterColumn("process_runs")}`,
```

(The `UPDATE` target is unaliased, so Postgres names it `process_runs`. A subquery is allowed in `RETURNING`. Task 8 exercises this statement live, because no unit test runs the SQL.)

- [ ] Run `cd app && npx vitest run src/__tests__/processes-storage.test.ts`. Expected: all tests pass, old and new.
- [ ] Commit: `#256: the run read path returns a test run's requester`.

### Task 3 · API route: the member-visible contract

**Files:** `app/src/__tests__/api-processes.test.ts`

- [ ] In the `run()` fixture (typed `ApiProcessRun`), add `requested_by: null,` after `cancel_requested_at: null,`. Without it `astro check` fails on the new required field.
- [ ] In `describe("the run ledger and the re-run verb (M5-C)", …)`, after `"lets a member read the ledger"`, add:

```ts
  it("returns who requested a test run, and null for a triggered run (#256)", async () => {
    vi.mocked(listRuns).mockResolvedValue([
      run({ is_test: true, requested_by: "kc-alice" }),
      run({
        id: "3a9f1c2e-0000-4000-8000-0000000000d2",
        is_test: false,
        requested_by: null,
      }),
    ]);
    const res = await call(runsRoute, member, { params: { runId: RUN_ID } });
    expect(res.status).toBe(200);
    const body = (await res.json()) as { runs: ApiProcessRun[] };
    expect(body.runs.map((r) => [r.is_test, r.requested_by])).toEqual([
      [true, "kc-alice"],
      [false, null],
    ]);
  });

  it("404s the ledger, requester included, for a process outside the caller's groups", async () => {
    vi.mocked(getProcess).mockResolvedValue(process({ group_id: OTHER }));
    const res = await call(runsRoute, member, { params: { runId: RUN_ID } });
    expect(res.status).toBe(404);
    expect(listRuns).not.toHaveBeenCalled();
  });
```

(`ApiProcessRun` is already imported as a type from `@/lib/processes/storage` in this file; `getProcess`, `process()`, `OTHER` and `member` are existing helpers.)

- [ ] Run `cd app && npx vitest run src/__tests__/api-processes.test.ts`. Expected: passes. The route passes storage output through and needs no change. These tests pin the contract and its visibility.
- [ ] Commit: `#256: pin requested_by on the runs API`.

### Task 4 · Run row: failing component tests

**Files:** `app/src/__tests__/process-run-requester.test.tsx` (new)

- [ ] Create it, modelled on `process-run-cancel.test.tsx`:

```tsx
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";

/**
 * #256: a test run is marked as one and names who clicked *Run once*. The
 * stored value is the IdP subject id; the viewer's own runs say "you".
 */

const { state } = vi.hoisted(() => ({ state: { runs: [] as unknown[] } }));

vi.mock("@/lib/processes/queries", () => ({
  useRuns: () => ({ data: state.runs, isLoading: false }),
  useRerunRun: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useCancelRun: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useHardwareProfiles: () => ({ data: undefined }),
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

import { RunsCard } from "@/components/processes/ProcessDetailPage";

const baseRun = {
  id: "run-0", process_id: "p1", source_id: null, revision_id: "rev-missing",
  status: "succeeded", attempts: 1, input_items: [], output_items: [],
  log_ref: null, error: null, rate_deferred_until: null, is_test: false,
  created_at: "2026-12-10T01:00:00Z", started_at: null, finished_at: null,
  phase: null, phase_detail: null, cancel_requested_at: null, requested_by: null,
};

function renderCard(viewerSub: string | null = "kc-viewer") {
  return render(
    <RunsCard
      id="p1"
      canMutate={false}
      isExtractor={false}
      revisions={[]}
      viewerSub={viewerSub}
    />,
  );
}

describe("RunRow test-run requester (#256)", () => {
  it("marks a test run and names its requester, with the id as the tooltip", () => {
    state.runs = [{ ...baseRun, is_test: true, requested_by: "kc-alice" }];
    renderCard();
    expect(screen.getByTestId("run-test")).toHaveTextContent("Test run");
    const requester = screen.getByTestId("run-requester");
    expect(requester).toHaveTextContent("requested by kc-alice");
    expect(within(requester).getByText("kc-alice")).toHaveAttribute("title", "kc-alice");
  });

  it("says you when the viewer requested it", () => {
    state.runs = [{ ...baseRun, is_test: true, requested_by: "kc-viewer" }];
    renderCard("kc-viewer");
    const requester = screen.getByTestId("run-requester");
    expect(requester).toHaveTextContent("requested by you");
    expect(within(requester).getByText("you")).toHaveAttribute("title", "kc-viewer");
  });

  it("names the id when the viewer is not known yet", () => {
    state.runs = [{ ...baseRun, is_test: true, requested_by: "kc-viewer" }];
    renderCard(null);
    expect(screen.getByTestId("run-requester")).toHaveTextContent("requested by kc-viewer");
  });

  it("still marks a test run whose request was pruned, without a requester", () => {
    state.runs = [{ ...baseRun, is_test: true, requested_by: null }];
    renderCard();
    expect(screen.getByTestId("run-test")).toHaveTextContent("Test run");
    expect(screen.queryByTestId("run-requester")).toBeNull();
  });

  it("shows neither on a triggered run", () => {
    state.runs = [{ ...baseRun }];
    renderCard();
    expect(screen.queryByTestId("run-test")).toBeNull();
    expect(screen.queryByTestId("run-requester")).toBeNull();
  });
});
```

- [ ] Run `cd app && npx vitest run src/__tests__/process-run-requester.test.tsx`. Expected: **fails**. There is no `run-test` test id, no `run-requester`, and the `viewerSub` prop does not exist (`astro check` flags it too).

### Task 5 · Run row: implement the marker and the requester

**Files:** `app/src/components/processes/ProcessDetailPage.tsx`

- [ ] `RunRow` props: add `viewerSub` to the destructuring and to the prop type:

```tsx
  /** #256: the viewer's subject id, so their own test runs say "you"; null
   * until the auth context loads. */
  viewerSub: string | null;
```

- [ ] Replace the existing badge line `{run.is_test && <Badge variant="outline">test</Badge>}` with:

```tsx
          {run.is_test && (
            <Badge variant="outline" data-testid="run-test">
              Test run
            </Badge>
          )}
```

- [ ] In the detail line (the `<div className="text-sm text-muted-foreground">` holding inputs, attempt and hardware), after the `{hardware && (…)}` fragment, add:

```tsx
          {run.requested_by && (
            // #256: who clicked *Run once*. The stored value is the IdP
            // subject id (the same `sub` the audit log records); there is no
            // directory to resolve it to a name, so the viewer's own runs say
            // "you". Absent on triggered runs and once the request is pruned.
            <>
              {" · "}
              <span data-testid="run-requester">
                requested by{" "}
                {run.requested_by === viewerSub ? (
                  <span title={run.requested_by}>you</span>
                ) : (
                  <span className="tech break-all" title={run.requested_by}>
                    {run.requested_by}
                  </span>
                )}
              </span>
            </>
          )}
```

- [ ] `RunsCard`: add an optional prop so the existing `RunsCard` tests (`process-run-cancel.test.tsx`, `process-run-row-hardware.test.tsx`) stay unchanged:

```tsx
  /** #256: the viewer's subject id (see RunRow). */
  viewerSub?: string | null;
```

with `viewerSub = null` in the destructuring, and pass `viewerSub={viewerSub}` to each `<RunRow … />`.

- [ ] `ProcessDetailContent`: next to `const canMutate = useCanMutate(process?.group_id);` (before any early return; hook order), add:

```tsx
  const { data: me } = useAuthMe();
```

and pass `viewerSub={me?.identity?.sub ?? null}` to `<RunsCard … />`. `useAuthMe` is already imported and shares its `authKeys.me()` cache with `useCanMutate`, so this adds no request.

- [ ] Run `cd app && npx vitest run src/__tests__/process-run-requester.test.tsx src/__tests__/process-run-cancel.test.tsx src/__tests__/process-run-row-hardware.test.tsx`. Expected: all pass.
- [ ] Commit: `#256: the run row marks test runs and names who requested them`.

### Task 6 · Docs

**Files:** `docs/processes.md`, `docs/backend.md`, `docs/FEATURES.md`, `docs/ISSUES.md`

- [ ] `docs/processes.md`, section `## Test runs ("Run once")`: add this bullet after the "**It starts within about a minute**" bullet:

```markdown
- **The run says who asked for it.** In the runs list a test run carries a
  **Test run** badge and "requested by …": *you* for your own, otherwise the
  requester's identity-provider subject id (the same id the audit log
  records; the platform has no directory to turn it into a name).
  `GET /api/processes/[id]/runs` returns it as `requested_by`, which is
  `null` for triggered and cron runs. It is read from the test request, so
  once the finished request is pruned (`PROCESS_CHECKS_RETENTION_DAYS`,
  30 days) the run still shows **Test run** but no longer says who asked.
  The audit log keeps the `test` entry on the process (who and when, not
  which run). A re-run of a test run still names whoever clicked
  **Run once**, not who re-ran it; the re-run has its own audit entry.
```

- [ ] `docs/backend.md`, the `/api/processes/[id]/runs` row: change the description to `The run ledger (member+), newest first; \`?limit\` clamped server-side. Each run carries \`requested_by\`: the subject id that requested a test run, \`null\` for triggered/cron runs and once the request is pruned (#256)`.
- [ ] `docs/FEATURES.md`, the `UI test-run drain (#55)` row: append `The run row marks a test run and names its requester (\`requested_by\`, read from the check; #256).` before `Author contract: …`.
- [ ] `docs/ISSUES.md`: add an accepted-limitation entry in "Known limitations / residual risk", after the newest entry there. Take the number per the file header: `grep -n '^### I-' docs/ISSUES.md`, sort numerically, use max + 1 (I-202 at the time of writing; re-check after rebasing on `main`):

```markdown
### I-202 · A test run's requester is forgotten when its request is pruned 🟡
The runs list and `GET /api/processes/[id]/runs` name who requested a test
run by reading the `process_checks` row the #55 drain links to the run
(#256). The hourly history sweep deletes finished checks after
`PROCESS_CHECKS_RETENTION_DAYS` (30), and from then on the run shows
**Test run** with no requester. The audit log's `test` entry on the process
keeps who and when, but not which run. Accepted: "who started this test
run?" is asked about recent runs. If the requester must outlive the check,
the drain can write a `process_runs.requested_by` column (needs a reserved
migration number), and the read path then coalesces the column with the
current lookup.
- Tracked in: `app/src/lib/processes/storage.ts` (`requesterColumn`); `docs/processes.md` "Test runs".
```

- [ ] Commit: `#256: document where a test run's requester shows`.

### Task 7 · Gates

- [ ] From the worktree root: `npm run verify`. Expected: green (app typecheck, build, bundle check, unit tests).
- [ ] `git status`: only the files above have changed, and no `package-lock.json` diff is staged.
- [ ] Not run: `uv run pytest` and `uv run ruff check .`. The pipeline is not touched (D6). Say so in the PR body.

### Task 8 · Lead-only live check (compose stack)

Not for a teammate. It needs the Docker stack and the dev server, both singletons.

- [ ] Stack up (`docker compose up -d`), the app on the branch (`cd app && npm run dev`), and a process with a deployed revision (for example one from `uv run python -m pipeline.demo seed` in `services/pipeline`, or any transform with a revision).
- [ ] On `/processes/<id>`, click **Run once**. Within about a minute the new row in **Recent runs** shows the **Test run** badge and **requested by you**. Hovering "you" shows the subject id (`dev-user` in bypass mode, a UUID under Keycloak).
- [ ] The API agrees: `curl -s http://localhost:4321/api/processes/<id>/runs | jq '.runs[] | {id, is_test, requested_by}'` shows the requester on the test run and `null` on any triggered run.
- [ ] One row per run, and the plan uses the index: `docker compose exec database psql -c "EXPLAIN SELECT r.id, (SELECT c.requested_by FROM stac_higher.process_checks c WHERE c.process_id = r.process_id AND c.run_id = r.id ORDER BY c.requested_at LIMIT 1) FROM stac_higher.process_runs r WHERE r.process_id = '<id>' ORDER BY r.created_at DESC LIMIT 50;"`. The subplan should use `process_checks_process_idx` (on a near-empty table a seq scan is also fine).
- [ ] Exercise the other two statements, which no unit test runs against Postgres: click **Run once** again, **Cancel** the new run while it is queued or running (no 500; the row ends `cancelled` and still says **requested by you**), then **Re-run** it (toast "Re-run queued", no 500, and the row still names you). This proves the `cancelRun` CTE select and the `rerunRun` `RETURNING` subquery are valid SQL.
- [ ] Optional, the pruned case: `docker compose exec database psql -c "DELETE FROM stac_higher.process_checks WHERE run_id = '<that run id>';"` deletes only the check row for the run you just made. Reload, and the row keeps **Test run** with no requester.
- [ ] e2e: no spec needs updating. `app/e2e/processes.spec.ts` is read-mostly by design. It never deploys or runs a process ("Deliberately NOT deployed: the suite runs against a shared DB"), and no spec asserts on the runs list or the old `test` badge text. So the run-row change is covered by the component tests in Task 4, and no e2e run is owed for this issue.

## Open questions for the lead

1. **Opaque requester for other users.** Another user's test run shows their raw `sub` (a Keycloak UUID). Showing a name would mean storing `name`/`email` on the request at click time, which needs a column and a migration. This plan accepts the `sub` and adds "you" for the viewer's own runs. Rule whether that is enough or whether to file a follow-up.
2. **Badge text.** The existing `test` badge becomes **Test run**. No test or e2e asserts the old text. Say so if the short form should stay.
3. **ISSUES.md entry.** The 30-day loss is recorded as an accepted limitation (I-202 at the time of writing). Drop Task 6's last step if documenting it in `docs/processes.md` is enough.

## Review Focus

- The four SQL statements in `storage.ts`: alias correctness (`r`, `upd`, `process_runs`), that `RUN_COLUMNS` is untouched, and that `cancelRun` stays one statement.
- `toApiRun` never emits `undefined` for `requested_by`.
- The run row renders nothing extra for a triggered run, and the badge without a requester for a pruned test run.
