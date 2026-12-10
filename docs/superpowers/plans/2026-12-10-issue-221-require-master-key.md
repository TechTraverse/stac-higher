# #221: the pipeline refuses to start without a usable credentials key

Issue: #221. Rules: `backend-invariants` (pipeline logging; credentials are
write-only), `project-conventions`. No migration, no contract fixture.

**Goal:** a missing or malformed `CREDENTIALS_MASTER_KEY` can no longer make
deliveries vanish: the pipeline refuses to start, `deliver` records its rows
before checking the key, and `npm run setup` gives a developer a valid key.

## Findings that shaped the plan (verified on `main` at 96c7bfc)

- `deliver` (`jobs/dispatch.py`) checked the key before `pre_record`; the
  outbox row was already claimed, so a missing key left nothing to retry.
- A wrong but well-formed key is already handled: `decrypt_credentials`
  turns `EnvelopeError` into `AdapterBuildError`, which `deliver` settles
  through `_fail_batch` after `pre_record`.
- Only the `pipeline` Deployment / compose service runs `pipeline.main`
  (the image's default `CMD`); every other job overrides the command.
- The app accepts base64url keys; the pipeline (`b64decode(validate=True)`)
  does not.

## Changes

1. `main.py`: `require_master_key` validates with `load_master_key` before
   the worker starts; `main()` logs the reason (never the key) at CRITICAL
   and exits 2. In `main()`, not `Settings.from_env`, so tests that build
   `Settings` without a key are unaffected.
2. `jobs/dispatch.py`: the key check moves after `pre_record`,
   `load_target` and config parsing; without a key the batch is settled
   through `_fail_batch` on the association's backoff.
3. `scripts/dev-setup.mjs` + `npm run setup`: creates `.env` from
   `.env.example` with a generated key, fills a blank key, never overwrites
   an existing one, exits 1 naming the problem when the existing key is one
   the pipeline would refuse. Owner-only file mode on create.
4. Docs: README "Run it" (`openssl` leaves the prerequisites), `.env.example`,
   `docs/connections.md` ("The master key"), `app/README.md`, the
   `load_key_or_skip` docstring.

## Deviations

- **No compose interpolation guard** (`${CREDENTIALS_MASTER_KEY:?…}`, which
  the issue said to consider). Compose interpolates the whole file on every
  command, so a missing key would break `docker compose exec database psql`
  and starting any subset of services, not just the pipeline. The
  pipeline's own start-up refusal names the variable already.
- The intentional key-less degradations (public-only process fetches,
  unchecked private images, the drain and health-sweep no-ops) are left as
  they are; with the start-up check they are only reachable in tests.

## Gates

`uv run pytest` and `uv run ruff check .` in `services/pipeline`;
`npm run verify`.
