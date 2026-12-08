# Authentication (Phase 1)

OIDC authorization-code + PKCE login in the Astro app, with a claims-mapping
layer that keeps the app IdP-agnostic and a dev-bypass mode that keeps local
dev, unit tests, and e2e working with zero IdP setup.

## Modes

| Mode | When | Behavior |
|---|---|---|
| `bypass` | Default in dev when no OIDC env is set, or `AUTH_MODE=bypass` | Every request resolves to a static dev identity (default: an `operator` in `earth-observation`). No IdP involved. Refused in production builds unless `AUTH_BYPASS_FORCE=true` (loud warning). |
| `oidc` | Any OIDC env present, `AUTH_MODE=oidc`, or any production build | Real login against the configured issuer (Keycloak in compose). Anonymous requests keep working for the built-in catalog reads and pages; the generic `/api/proxy`, `POST /api/extensions/preview` and `/resolve-schema` require a login (see "Login-only utilities"). |

## Environment variables

| Var | Default | Purpose |
|---|---|---|
| `AUTH_MODE` | auto | `oidc` \| `bypass` (see above) |
| `OIDC_ISSUER` | `http://localhost:8180/realms/stac-higher` | Browser-facing issuer |
| `OIDC_ISSUER_INTERNAL` | = `OIDC_ISSUER` | Server-to-server issuer base (e.g. `http://keycloak:8080/realms/stac-higher` when the app runs inside compose). Discovery/token/JWKS use it; authorize/end_session URLs are rewritten to the public issuer. |
| `OIDC_CLIENT_ID` | `stac-higher-app` | Public PKCE client |
| `OIDC_REDIRECT_URI` | `http://localhost:4321/api/auth/callback` | Registered redirect URI |
| `SESSION_SECRET` | — | Required for OIDC login. Any long random string; encrypts the session cookie (AES-256-GCM via SHA-256 of the secret). |
| `SESSION_MAX_AGE_S` | `28800` (8 h) | Absolute session-cookie lifetime (re-sealed on each token refresh) |
| `AUTH_CLAIMS_MAPPING` | — | Inline JSON claims-mapping config |
| `AUTH_CLAIMS_MAPPING_FILE` | — | Path to a JSON claims-mapping config |
| `DEV_AUTH_IDENTITY` | — | JSON partial identity for bypass mode, e.g. `{"name":"Weather Admin","groups":["weather"],"roles":["admin"]}` |
| `AUTH_BYPASS_FORCE` | — | `true` allows bypass in production builds. Dangerous; loudly logged. |
| `AUTH_BEARER_AUDIENCES` | `stac-higher` | Comma-separated values matched against the claim named by `AUTH_BEARER_AUDIENCE_CLAIM` (`aud` values, or allowed client ids in `client_id` mode) on `Authorization: Bearer` JWTs hitting `/api/*` (see below). The default `stac-higher` stays in force in `client_id` mode, so the app client id must be listed. Mirrors the proxy's `ALLOWED_JWT_AUDIENCES`. |
| `AUTH_BEARER_AUDIENCE_CLAIM` | `aud` | The claim `AUTH_BEARER_AUDIENCES` is matched against. `aud` (Keycloak, Entra, most IdPs; unchanged behaviour), or `client_id` (Cognito access tokens): `AUTH_BEARER_AUDIENCES` then lists allowed client ids, and a token carrying any `aud` is rejected. Trimmed, case-sensitive; any other value fails config load, so every request 500s with the message. Same semantics at the enforced proxy (R-3). |

Local OIDC login against the compose Keycloak needs only:

```
SESSION_SECRET=<any long random string>
AUTH_MODE=oidc            # or set OIDC_ISSUER etc. explicitly
```

## Claims mapping (ROADMAP §5.5)

`app/src/lib/auth/claims.ts` maps arbitrary claim paths to the canonical
`{ sub, email, name, groups, roles }` model. The app only ever consumes the
mapped output. Config fields (all optional; Keycloak defaults shown):

```jsonc
{
  "sub": "sub",
  "email": "email",
  "name": ["name", "preferred_username", "email", "azp"], // first match wins
  "groups": "groups",                    // dot paths: "realm_access.roles"
  "roles": "realm_access.roles",
  "groupMap": { "<raw>": "<canonical>" }, // e.g. Entra GUIDs → names
  "roleMap": { "<raw>": "member|operator|admin" }
}
```

(`azp` is the last-resort display name for client-credentials tokens —
service accounts carry no profile claims, but `azp` names the OAuth client.)

After `roleMap`, anything outside `member`/`operator`/`admin` is dropped.
Examples: Cognito → `{"groups":"cognito:groups","roles":"cognito:groups","roleMap":{"stac-operators":"operator"}}` (Cognito access tokens carry `client_id` instead of `aud`, so also set `AUTH_BEARER_AUDIENCE_CLAIM=client_id` and list the app client id in `AUTH_BEARER_AUDIENCES`);
Entra → `{"sub":"oid","email":"preferred_username","roles":"roles","roleMap":{"Operator":"operator"}}`.

## Session

Encrypted+authenticated JWE cookie (`sh_session`, httpOnly, SameSite=Lax,
`secure` on https) holding access/refresh/ID tokens — chunked across
`sh_session.N` cookies when large. Identity is derived per request from the
access token through the claims mapper; the middleware refreshes the access
token when it expires within 60 s and re-seals the cookie. Refresh failure
degrades to anonymous, never to an error page.

## Bearer tokens on `/api/*` (Phase 7 push ingest)

External push clients are not browsers — no PKCE login, no session cookie —
but the push flow requires them to call the app (`POST /api/uploads` is the
only presign mint, ADR 0005). In `oidc` mode the middleware therefore also
accepts `Authorization: Bearer <JWT>` on `/api/*` requests
(`app/src/lib/auth/bearer.ts`):

- **Verification**: signature against the issuer JWKS (`jose`, JWKS URI from
  the same cached OIDC discovery the session path uses — never re-discovered
  per request), standard `exp` and `iss` checks (`iss` may be either
  `OIDC_ISSUER` or `OIDC_ISSUER_INTERNAL` — which one a server-to-server
  client sees depends on where it fetched its token), and the claim named by
  `AUTH_BEARER_AUDIENCE_CLAIM` (`aud` by default) must contain one of
  `AUTH_BEARER_AUDIENCES` (default `stac-higher`, mirroring the
  proxy's `ALLOWED_JWT_AUDIENCES`).
- **Claims mapping**: verified claims run through the same claims mapper as
  session identities, so `locals.auth` is a normal `CanonicalIdentity` —
  the permission guard, group scoping, and audit rows (`actor` = token
  `sub`) work unchanged.
- **Precedence**: a valid session cookie wins; the bearer path is tried only
  when no session identity resolved. Bypass mode is untouched (everything is
  already the static dev identity; bearer headers are ignored).
- **Degrade semantics**: an invalid/expired/wrong-audience bearer token
  degrades to **anonymous** — exactly the posture of a failed session
  refresh (warn in the log, never an error page). A gated route then 401s
  normally with `{ error, code: "unauthenticated" }`.
- When `locals.auth` came from a bearer token, the middleware also sets
  `locals.bearerToken` (the raw token) — the ADR 0008 BFF catalog route
  forwards it for bearer callers instead of a session token (Phase 7 §4.3).

Tokens come from the IdP's **client-credentials grant on a confidential
client** with the `stac-higher` audience mapper — deployments create their
own (full push client contract: [`push-ingest.md`](push-ingest.md)). For local dev the realm file
ships a `stac-higher-push` client (secret `stac-higher-push-secret`; its
service account is an operator in `earth-observation`) — a dev-only artifact
with the same never-deploy caveat as the ADR 0002 test clients. Realm-file
edits only take effect after `docker compose down -v`:

```
curl -s http://localhost:8180/realms/stac-higher/protocol/openid-connect/token \
  -d grant_type=client_credentials \
  -d client_id=stac-higher-push \
  -d client_secret=stac-higher-push-secret
```

### Audience claim at the proxy

`AUTH_BEARER_AUDIENCE_CLAIM` also configures the derived stac-auth-proxy image
(`services/proxy-policy`). Cognito access tokens carry `client_id`, not `aud`,
and upstream stac-auth-proxy matches `aud` only, so every such token would be
refused. The setting picks the claim `ALLOWED_JWT_AUDIENCES` is checked
against:

- unset, blank or `aud`: upstream behaviour, unchanged.
- `client_id`: `ALLOWED_JWT_AUDIENCES` lists app client ids and the token's
  `client_id` must equal one of them. A token carrying `aud` is rejected in
  this mode.
- Any other value stops the proxy at startup with an error naming the setting.
  In `client_id` mode an empty `ALLOWED_JWT_AUDIENCES` accepts any client of
  the pool, and the proxy logs a startup warning saying so.

Since upstream v1.4.0 the proxy also checks every token's `iss` against the
issuer in the discovery document it fetched, or `OIDC_ISSUER` when set.
Compose fetches discovery in-network (`http://keycloak:8080/...`) while
tokens are minted at the public URL, so `docker-compose.yml` sets the
proxy's `OIDC_ISSUER=http://localhost:8180/realms/stac-higher`. Unlike the
app, the proxy accepts one issuer only: a token fetched from Keycloak's
in-network URL is refused there.

The app half is R-1's `AUTH_BEARER_AUDIENCE_CLAIM`; it has the same name and
values, and the two must agree.

## Routes & request context

- `GET /api/auth/login?returnTo=/path` — redirect to the IdP (PKCE + state +
  nonce in a sealed 10-min `sh_oidc_txn` cookie)
- `GET /api/auth/callback` — code exchange, ID-token verification (issuer
  JWKS via `jose`), session cookie, redirect to `returnTo`
- `GET /api/auth/logout` — clears the session, RP-initiated logout at the IdP
- `GET /api/auth/me` — the canonical `AuthContext` (never tokens); consumed
  by the header's `UserMenu`

Every request gets `locals.auth: AuthContext` from `src/middleware.ts`:

```ts
type AuthContext =
  | { authenticated: true; mode: "oidc" | "bypass"; identity: CanonicalIdentity }
  | { authenticated: false; mode: "oidc" | "bypass"; identity: null };
```

## BFF for built-in-catalog writes (ADR 0008)

The access token never reaches page JavaScript, so under auth enforcement the
browser cannot call the proxy's transaction endpoints itself. Built-in-catalog
mutations from the UI therefore go through `POST/PUT/PATCH/DELETE
/api/catalog/[...path]` (transaction endpoints only): the route reads the
session server-side, injects `Authorization: Bearer <access token>`, and
forwards to `BUILTIN_CATALOG_URL` (falls back to
the public catalog URL (`BUILTIN_CATALOG_PUBLIC_URL`, then `PUBLIC_BUILTIN_CATALOG_URL`). In dev-bypass
mode there is no token and none is attached — the pass-through proxy accepts
the write, so both postures share one code path. These routes are gated
(operator+) and audited like every other mutation. `stacFetch` routes
built-in-catalog writes here unconditionally; reads and external catalogs are
untouched. Since Phase 7 the route also brokers **bearer-caller** writes
(forwarding the caller's own token — the push path, `push-ingest.md`).

**Group ownership applies to session callers too** (issue #213). For every
write that targets an existing collection (collection update/delete, item
create/update/delete) the route applies the Settings route's rule
(`canManageCollection`, ADR 0003): unowned collections (no settings row /
`group_id` NULL) are writable by any operator; owned ones only by a member of
the owning group or an admin. Others get `403`, nothing is forwarded and no GC
mark is written. This is checked **fail closed**: unreadable settings give
`503`. The `externally_writable` precondition and the no-collection-create rule
remain bearer-only; the archived item-write check stays best-effort.

The checked id is also the forwarded id: each id segment is taken from the raw
(still-encoded) request path, decoded exactly once, and refused (400
`invalid_id`) if empty, `.`/`..`, malformed, or containing `/ \ ? #` or control
characters. Every other character, including `: @ & = + $ , ; %`, is accepted by the
route as a literal id character (the default login proxy, per review and not
verified here, refuses decoded paths containing `%` or `;`, so those two may
still fail in front of the route). The permission guard classifies the same raw
pathname with the same single decode, so what is forwarded is exactly what is
gated and audited. Ownership, settings lookups, GC marks and body checks use
the decoded id, the permission guard audits the same decoded id, and the
upstream URL is rebuilt with `encodeURIComponent` per segment. Write bodies for
an existing target must be strict UTF-8 JSON (400 `invalid_body` otherwise — the
catalog's Python parser accepts forms JS rejects, e.g. UTF-16 or `NaN`). Body
targets must match the URL (400 `target_mismatch`): collection PUT must carry
`id` equal to the URL id (PATCH may omit it); item `collection`, and `id` on item
PUT/PATCH, if present, must match; JSON Patch ops on `/id`, `/collection` or the
whole document are refused. Applies to session and bearer callers alike.

**Enforced-stack operator step (Phase 7, ADR 0015):** the auth-enforced
overlay's proxy write policy exempts app-mediated writes via the
`X-BFF-Auth` header, so `CATALOG_BFF_SHARED_SECRET` must be set on **both
sides**. The overlay's `${CATALOG_BFF_SHARED_SECRET:?}` interpolation covers
only the **proxy** — the app is not a compose service, so its copy comes
from the shell/`.env` where the dev server (or app container) runs:

```
export CATALOG_BFF_SHARED_SECRET=$(openssl rand -hex 32)   # or put it in .env
docker compose -f docker-compose.yml -f infra/compose.auth-enforced.yml up -d --build --wait
```

An app running against the enforced stack **without** the secret silently
loses UI writes to non-externally-writable collections (the proxy treats
them as external) — export it for both before starting either. Pass-through
mode ignores it entirely.

## RBAC & audit (ROADMAP §7, §5.5)

The permission guard (`src/lib/authz/guard.ts`, called from
`src/middleware.ts`) consumes `locals.auth` exclusively:

- **Reads stay open** — the built-in catalog's reads and the pages are not
  gated on login. External catalogs are not part of this: the generic
  `/api/proxy` that reads them requires a login (see "Login-only utilities").
  (The platform surfaces — connections, associations, settings,
  alerts, channels, audit — require authentication and are group-scoped
  in-route.)
- **Gated API mutations** require the `operator` or `admin` role. The
  gated-route table (`src/lib/authz/permissions.ts`) now spans the whole
  platform surface: extensions CRUD, connections CRUD + `test` +
  host-key reset, ingest/deliver associations (+ `backfill`, `redeliver`),
  notification channels CRUD, alert `ack`/`resolve`, collection settings
  PUT, presigned-upload minting (`POST /api/uploads`; canonical mode — body with
  `item` — is browser-session only and group/archived-checked, #214), and the ADR 0008
  catalog BFF (`/api/catalog/[...path]` transaction writes). The audited
  action enum is `create | update | delete | test | backfill | redeliver |
  ack | resolve`. Anonymous → `401`, insufficient role → `403`, both with
  the JSON shape `{ error, code }`
  (`code: "unauthenticated" | "forbidden"`). GROUP ownership (operators act
  only within their own groups) needs the row, so it is enforced inside the
  routes, not the guard. Deliberately ungated: `POST /api/alerts/read`
  (personal read-watermark, member+).
- **Login-only utilities**: `/api/proxy` (every method), `POST /api/extensions/preview` and
  `/api/extensions/resolve-schema` fetch a caller-supplied URL server-side, so
  they answer `401` to anonymous callers (any signed-in account is enough, even one with no roles; the
  guard does not gate them, the routes check `locals.auth`). That is only as strong as the identity provider's registration policy: if anyone can register, anyone can sign in and use these. `/api/proxy` never forwards the caller's `Authorization` or `Cookie` upstream, and its own 401 carries `X-Proxy-Login-Required: 1`, which is how the client tells it from an upstream catalog's 401. Catalogs imported from STAC Index are proxied by default, so signed-out users see the sign-in message for those; a catalog that allows direct browser access works signed out with "Proxy through server" turned off. `resolve-schema`
  is also called by the extension panels on the item and collection forms,
  whose pages have no login gate: an anonymous visitor sees the panel's
  error line "Sign in to load this extension's fields" instead of the fields. `/api/proxy` is the
  browser's path to external catalogs, so a signed-out visitor sees "Sign in
  to browse external catalogs" on the browse pages, the catalog "Test
  connection" toast and the StacIndex import dialog; catalogs that are not
  proxied are read directly by the browser and are unaffected. In dev-bypass
  mode the static identity counts as signed in. All three go through `safeFetch`, which refuses private, loopback and
  IANA special-purpose (not globally routable) addresses and re-checks every
  redirect hop; only a few harmless headers survive a cross-origin redirect.
- **Every gated mutation lands one `stac_higher.audit_log` row** (allowed or
  denied), as do OIDC login/logout. The table is append-only (DB triggers
  reject UPDATE/DELETE/TRUNCATE) and monthly-partitioned since migration 018
  (ADR 0012 — rows die only by partition DETACH+DROP); `detail` is redacted
  of credential-shaped keys/values before insert (`src/lib/audit/log.ts`)
  and audit failures log loudly but never fail the audited request.
- `GET /api/audit?limit&before` — the paginated audit viewer (M2 exposes it
  on `/monitoring`-adjacent surfaces; also consumable directly).
  Operators see rows whose `actor_groups` overlap their own groups; admins
  see everything; members/anonymous are rejected.

Compatibility: the dev-bypass identity defaults to an **operator**, so local
dev, unit tests, and the e2e suite keep passing without an IdP or login.
Collection ownership defaults for pre-existing collections:
`docs/decisions/0003-preexisting-collections.md`.
