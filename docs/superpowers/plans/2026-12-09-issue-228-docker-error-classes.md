# Issue #228: classify Docker create/start failures; cap inline code size

Tracking: #228

## Verified from the code

- `DockerExecutor._request` raises `EngineHTTPError` (a subclass of `ExecutorUnavailable`) for every HTTP answer. `submit()` re-raises it unchanged except for 404 "No such image" (`ImageMissing`) and the two hardware refusals. The runner's `ExecutorUnavailable` branch calls `infrastructure_transition` + `requeue_without_attempt`: status `queued`, attempt restored, retry in 60 s. No cap, no backoff, no counter.
- So a 400/403/409/5xx on create, or a 400/500 "executable file not found" on start, requeues forever.
- The start path already reaps on `ExecutorUnavailable`; any other exception from start would skip it.
- Kubernetes mirrors: a 422 or an admission denial is `RunRejected` (dead, no retry); anything else stays unavailable.
- The code travels as one env string `STAC_HIGHER_PROCESS_CODE_B64` (base64: 4/3 inflation). Linux caps one env string at `MAX_ARG_STRLEN` = 131072 bytes including `NAME=`. The exec fails at container start. The app has no cap.
- Processes are edited by deploying an immutable revision (`processRevisionCreateSchema`); `processUpdateSchema` carries no code. A stored oversized revision is therefore never re-validated by unrelated edits.

## Decisions

Engine answers, create and start (a new `RunStartFailed` spends an attempt and dies on budget, like `ImageMissing`; `RunRejected` dies at once):

| Answer | Class |
| --- | --- |
| connection error, timeout | unavailable (requeue, no attempt) |
| 502/503/504 | unavailable |
| create 404 No such image | `ImageMissing` (unchanged) |
| create/start 400 | `RunRejected`: same config, same answer |
| start 500 with an OCI marker for the command (executable not found, no such file, permission denied, exec format error, argument list too long) | `RunRejected` |
| any other 4xx (403, other 404, 409, 422) | `RunStartFailed`, generic message |
| any other 5xx (incl. other OCI runtime errors) | `RunStartFailed`: ambiguous, so the choice that cannot loop |

Cleanup: every failed start reaps the created container, whatever the exception. A create that fails ambiguously (5xx/timeout) best-effort deletes the container by name.

Size: `MAX_CODE_BYTES = 90_000` UTF-8 bytes of code (base64 120,000, leaving ~11 KB under 131,072 for the name, the runner and padding). The app counts bytes, not characters. The pipeline rejects larger code in `build_run_spec` as `RunRejected` (dead, clear message), covering stored oversized revisions, and `DockerExecutor.submit` rejects any env string over the OS limit. Shared via `tests/contract-fixtures/process-code-limit.json`.

## Tests first

pytest: each table row; reap on every start failure; runner outcomes (dead / failed / queued); code cap; fixture. vitest: schema cap and fixture.
