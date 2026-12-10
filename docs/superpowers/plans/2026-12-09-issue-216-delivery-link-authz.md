# Link changes need connection-usage rights (#216)

Tracking: #216

## Finding

`PUT .../connections/[assocId]` checked "may this caller use the connection"
only for ingest links that sent a `config`. A collection's manager can see a
link whose connection belongs to another group (and any operator manages an
unowned collection), so they could change a delivery link's path template and
overwrite mode, then `backfill` / `redeliver`, writing with that group's stored
credentials. `backfill` and `redeliver` had no usage check at all.

## Change

- `refuseUnusableLinkConnection(auth, association)` in
  `app/src/lib/associations/access.ts`: allows admin or a member of
  `association.connectionGroupId` (already on the loaded row, no query); else
  403 `forbidden`. The caller can already see the link, so 403 not 404.
- PUT: call it for every update except a bare `{ enabled: false }`, both
  directions. The existing ingest `resolveUsableConnection` stays for the
  reference-mode and extractor checks.
- `backfill` and `redeliver`: call it after the visibility load.
- DELETE, `impact`, and a bare disable stay open to the collection's manager:
  they only stop a flow, so refusing them would lock an owner into delivering
  their data to another group's server.
- Left as-is: `ingest-files/retry|dismiss` (re-drive files the link already
  listed; no new paths or destinations).

## Tests (written first)

`api-associations.test.ts`, `api-backfills.test.ts`, `api-deliveries.test.ts`:
outsider 403 / in-group and admin pass / bare disable and DELETE allowed, per
direction; ungrouped connection is admin-only.
