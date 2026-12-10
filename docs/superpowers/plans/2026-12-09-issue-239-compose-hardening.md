# Compose hardening (loopback ports, log caps, runtime-image build)

Tracking: #239

## Findings (checked against the repo)
- `docker-compose.yml` published 10 ports as `"HOST:CONTAINER"` (all interfaces); `infra/compose.test-servers.yml` published SFTP/FTP/FTPS ports the same way. `compose.auth-enforced.yml` and `compose.strict-image-policy.yml` publish nothing.
- No `logging:` or memory limits anywhere.
- No `host.docker.internal`, `host-gateway` or `extra_hosts` in any compose file or workflow. Containers reach each other over the compose network by service name; browser-facing URLs (`OIDC_ISSUER`, public catalog URL) say `localhost` and are used by the host browser, not by containers. CI's e2e job reaches `localhost:PORT` on the runner, which a 127.0.0.1 bind serves.
- Memory: no per-service RSS measurement in docs (only a one-off itemize RSS note in ISSUES), so no limits.

## Changes
1. Bind every published port to `127.0.0.1` (base file and test-servers overlay); new opt-in `docker-compose.lan.yml` using `ports: !override`.
2. `x-logging` anchor (json-file, 10m x 3) on every service, including one-shot jobs; inlined in the test-servers overlay (anchors do not cross files).
3. Profile `runtime-images`: build-only services `process-runtime`, `process-runtime-stactools`, `image-scanner` mirroring `docker-bake.hcl`; `docker compose --profile runtime-images build`.
4. `docs/backend.md`: loopback, overlay, log caps, no memory limits and why, runtime-image build, "Freeing disk space". ISSUES I-123 note.
5. `app/src/__tests__/compose/compose.test.ts` parses the YAML (`yaml`, already a dependency) and pins loopback ports, log caps, overlay parity and the profile.

## Gates
`npm run verify`; `docker compose config` renders (ports, logging, profile); pipeline compose-text tests.
Lead-only: live stack check (see PR body).
