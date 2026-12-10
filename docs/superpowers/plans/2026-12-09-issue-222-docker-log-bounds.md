# Issue #222: bound Docker run logs and container limits

Tracking: #222

## Verified against main

- `DockerExecutor.logs()` calls `_request(..., raw=True)`, which does `response.read()` on the whole log, then `_demultiplex` copies it, then `[:max_bytes]`. Peak memory is a multiple of the log size. Confirmed.
- `Reconciler._collect_exit` and `_collect_cancel` call `_log` (executor read AND object-store write) inside `repo.collecting(...)`, i.e. with the row `FOR UPDATE` lock and a connection open. Confirmed.
- The Docker `HostConfig` has no `LogConfig`, no `PidsLimit`, no `ReadonlyRootfs`. Confirmed.
- "The Kubernetes path already has all of these" is only partly true: the pod has `readOnlyRootFilesystem` plus size-limited emptyDir `/tmp` and workdir, and the kubelet rotates container logs (10 MiB), but no `pids` limit is set in the Job (it is kubelet config). So `PidsLimit` has no manifest equivalent to mirror.

## Decisions

1. **Read.** Stream `GET /containers/{id}/logs` in 64 KiB chunks through an incremental demultiplexer and stop (close the connection) after `max_bytes + 1` payload bytes. The first `max_bytes` are kept: this is what the function returned before for large logs, what `logs.cap()` (which appends the truncation marker to a head) and `docs/processes.md` ("Docker keeps the start") rely on. The extra byte only lets `cap()` see that the log was longer. Peak memory is O(max_bytes + chunk). `tail=` is not used: it is line-based, so it bounds nothing about bytes, and it would keep the end, which changes the documented behaviour.
2. **Lock ordering.** Read the log (bounded, executor only) BEFORE `repo.collecting(...)`. The object-store write stays inside the lock: the log key is per run, not per attempt, so a stale writer (a worker that read the log, then lost the row to another observer that requeued a retry) must not overwrite a later attempt's log. The container has already exited (or been stopped by cancel) when the read happens, so the bytes are final.
3. **Container spec.** `LogConfig` json-file `max-size=10m`, `max-file=3` (matches the kubelet's 10 MiB rotation; bounds host disk); `PidsLimit=1024`; for platform images (not user images) `ReadonlyRootfs` plus tmpfs `/tmp` and the image's workdir (`/home/runner`, `/home/scanner`), each sized `memory_mb`, as `kubernetes_manifests.build_job` does.
4. **Held back.** `ReadonlyRootfs` for user images: `docs/processes.md` ("What every user image gets") says it is deliberately not forced (VOLUMEs, image scratch). Unchanged.
