# #76: retry stalled S3 body reads so GOES staging stops dead-lettering runs

Issue: #76. Rules: `backend-invariants` (egress pinning stays in force,
pipeline logging), `project-conventions`. No migration, no contract fixture
(no shape crosses the app/pipeline boundary).

**Goal:** a stalled read from a public S3 source (NOAA NODD) is retried
where it happens, inside the adapter, so one stall no longer fails a whole
run and spends one of its two attempts.

## Findings that shaped the plan (verified on `main` at 47868f9)

- **Where the error comes from.** Staging (`process/staging.py`) fetches
  each remote input through the reference-mode association that owns the
  href (`build_remote_fetcher` → `association_for_href` →
  `S3Adapter.get`). `get()` calls `get_object`, then
  `resp["Body"].read()` into memory.
- **The body read is never retried.** The client is built with
  `connect_timeout 10`, `read_timeout 30`, `retries {"max_attempts": 2}`
  (legacy mode: one retry). Botocore's retries cover the request up to the
  response headers only. A stall while the body streams raises
  `ReadTimeoutError` from `StreamingBody.read()` with `endpoint_url=None`,
  which is exactly the issue's `Read timeout on endpoint URL: "None"`.
- **`read_timeout` is a gap, not a total.** It's the longest wait for the
  next bytes. An MCMIPC granule is ~40 MB (four on 2026-12-08: 39.9–40.9
  MB), so the failures are 30 s stalls mid-transfer, not files too big to
  finish. Raising the timeout alone only waits longer on a dead socket.
- **One stalled file fails the run.** `stage_inputs` gathers a run's inputs
  (4 at a time, `PROCESS_INPUT_STAGE_CONCURRENCY`); any failure raises
  `InputStagingError`, which `runner.py` treats as a failed attempt. The
  GOES demo gives both processes `max_attempts: 2` (`demo/goes/seed.py`),
  and every retry re-downloads all of the run's inputs.
- **s3transfer already does the right thing.** `download_fileobj`
  (s3transfer 0.19.1, a boto3 dependency, no new package) retries
  `ReadTimeoutError`, `IncompleteReadError`, `ResponseStreamingError` and
  socket errors during the body read, up to
  `TransferConfig.num_download_attempts` (default 5), restarting only the
  failed range, and pins ranged parts to the object's ETag (`IfMatch`).
- **Other `adapter.get` callers benefit too:** the extractor's
  `SourceAdapterByteSource.read` (`ingest/extract.py`) and post-ingest copies
  (`ingest/postingest.py`).
- **The issue's daily counts can't be re-measured.** They came from the
  database wiped on 2026-11-02, and no GOES demo runs now (see #75's
  follow-up comment). The fix is proven with a simulated stall; the live
  check needs a re-seeded GOES demo.

## Decisions

### D1. `S3Adapter.get` downloads through s3transfer
`get()` calls `client.download_fileobj(Bucket, Key, BytesIO, Config=…)` and
returns the buffer's bytes:

```python
_GET_TRANSFER = TransferConfig(
    num_download_attempts=5,
    multipart_threshold=8 * MB,
    multipart_chunksize=8 * MB,
    use_threads=False,
)
```

- **Ranged 8 MB parts, one at a time** (`use_threads=False`, so no extra
  threads inside the existing `asyncio.to_thread`). A stall re-fetches one
  part, not the file, and adds no parallel load on NOAA beyond today's
  four files at once.
- **Cost:** one `HeadObject` before the GETs, and ~5 ranged GETs instead of
  one for a 40 MB file. Anonymous HEAD works on a public bucket.
- **Memory unchanged:** the whole object still lands in memory, as now.
- **Errors keep their type, by unwrapping.** After the last attempt boto3
  raises `boto3.exceptions.RetriesExceededError("Max Retries Exceeded")`
  with the real error in `.last_exception`. Staging would then report
  `RetriesExceededError: Max Retries Exceeded` and lose the cause, so
  `get()` re-raises `last_exception` (chained `from` the wrapper) and
  `stage_inputs` still reports `ReadTimeoutError: …`.
- **A missing key fails at once, with different text.** The `HeadObject`
  404 is a `ClientError` and isn't retried, but a HEAD has no error body,
  so the message reads `(404) … HeadObject operation: Not Found` instead of
  `NoSuchKey`. Nothing parses that text on this path (the only code check,
  `finalize/store.py`, uses the platform client, and accepts `404` anyway);
  operators see the new wording in staging errors.
- **An object replaced mid-download** fails with s3transfer's
  `S3DownloadFailedError` (ETag no longer matches). NODD objects are
  immutable, so this is a correctness guard, not an expected path.

### D2. Request-level retries move to botocore's `standard` mode
`retries {"mode": "standard", "max_attempts": 3}` on the adapter's client:
backoff with jitter on throttling (`SlowDown`, 503) and transient errors,
two retries instead of one. Applies to every adapter call (list, put, move,
delete, test). `adaptive` mode is rejected: its client-side rate limiter
lives per client, and the adapter builds a new client per call, so it
would never learn.

### D3. Timeouts stay, as module constants
`connect_timeout 10` and `read_timeout 30` are unchanged, lifted to
`CONNECT_TIMEOUT_SECONDS` / `READ_TIMEOUT_SECONDS` so a test can shorten
them. No new environment variables: nothing suggests an operator needs to
tune them, and each knob is a support burden.

### D4. Scope
- **In:** `S3Adapter.get` (D1) and the adapter's client config (D2).
- **Out:**
  - the platform storage client (`storage/platform.py`, our own MinIO/S3
    bucket, not the failing path);
  - `fetch_public_url` (plain HTTPS fallback, 60 s timeout, no retry; not
    implicated in the issue);
  - cube reads (obstore, with their own retry config);
  - run-level retry budgets (`max_attempts` on the GOES revisions): not
    needed once a stall no longer fails the run, and they're demo config;
  - streaming to disk instead of memory (separate concern; matters only
    for much bigger products such as full-disk MCMIPF).

### D5. Visibility
s3transfer logs each retry at DEBUG (`s3transfer.download`). No new metric:
a retry that succeeds is not an operator problem, and one that doesn't
still surfaces as today's staging error.

### D6. No accepted-limitation entry
`docs/ISSUES.md` gets an entry only if stalls still dead-letter runs after
this change (the issue's fallback). Decided after the live check.

### Rejected
- **Only raising `read_timeout`:** waits longer on a stalled socket and still
  fails the run.
- **Lowering staging concurrency:** no evidence the stalls are caused by our
  own parallelism; would slow every run.
- **A retry loop in `stage_inputs`:** restarts whole files, and leaves the
  extractor and post-ingest callers unprotected.

## Tasks

- [x] **T1 fake server stalls.** Extend `tests/_fake_nodd.py`:
  `stalls[key] = n` makes the next `n` GETs of `key` send the headers and
  part of the body, then hang past the client's read timeout. Record request
  headers so a test can check for `Authorization` (anonymous stays
  unsigned) and `Range`.
- [x] **T2 adapter download (D1, D3).** `S3Adapter.get` via
  `download_fileobj` + `_GET_TRANSFER`; timeouts as module constants.
  Tests against the fake server (egress pinning monkeypatched as in
  `test_adapters.py`, read timeout ~0.5 s):
  - a body that stalls once returns complete, byte-identical data;
  - a 20 MB object is fetched in ranged parts and a stall re-fetches one part;
  - a key that stalls more times than `num_download_attempts` raises
    `ReadTimeoutError` (unwrapped, not `RetriesExceededError`), after
    exactly `num_download_attempts` GETs;
  - a missing key raises at once, with one request;
  - an anonymous connection sends no `Authorization` header.
- [x] **T3 client retries (D2).** `standard` mode, `max_attempts 3`. Test: a
  key answering 503 `SlowDown` once is fetched on the retry.
- [x] **T4 staging end to end.** `stage_inputs` with a real `S3Adapter` as
  `fetch_remote`, against the fake server with one stalled input: every
  input and the manifest are written, no `InputStagingError`.
- [x] **T5 docs.** `docs/connections.md` (the `S3Adapter` paragraph: reads
  retry stalled bodies, request retry mode, timeouts); `docs/FEATURES.md`
  row.

## Gates

`uv run pytest` and `uv run ruff check .` in `services/pipeline`;
`npm run verify` (repo root; no app change expected).

## Lead-only checks (for the PR body)

- **Live NODD read from the local stack:** fetch ~10 recent MCMIPC granules
  through `S3Adapter.get` on an anonymous `noaa-goes19` connection; record
  time per file, and any retries (DEBUG `s3transfer.download`).
- **Optional, long-running:** re-seed the GOES demo
  (`uv run python -m pipeline.demo goes-seed`) and leave it a day. Expect
  no dead runs whose error contains `ReadTimeoutError`. If they persist,
  record the limitation (D6).
