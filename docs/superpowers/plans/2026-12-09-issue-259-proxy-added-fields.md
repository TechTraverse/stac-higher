# Strip login-proxy additions before an item edit is saved

Tracking: #259

## Facts (from the repo and the pinned proxy, stac-auth-proxy v1.4.0)

- Every read the app makes goes through the proxy (`builtInCatalogUrl` is the
  proxy; the BFF write route forwards to it too). There is no undecorated read
  path from the app, and the stored copy is never visible undecorated.
- The proxy's `AuthenticationExtensionMiddleware` (on by default) rewrites
  every 2xx JSON response for `/`, `/collections`, `/collections/{c}`,
  `.../items`, `.../items/{i}` and `/search`:
  - appends `https://stac-extensions.github.io/authentication/v1.1.0/schema.json`
    to `stac_extensions` (if absent);
  - sets `auth:schemes.oidc = {type: "openIdConnect", openIdConnectUrl:
    <OIDC_DISCOVERY_URL>}` in `properties` (items) or at the top level
    (collections), merging into any existing `auth:schemes` dict;
  - appends `"oidc"` to `auth:refs` of each link that find_match says uses auth
    (without de-duplicating). Assets are not touched.
- The item form re-reads the latest item (decorated) before saving, and
  `mergeItemEdit` starts from `{...latest}`, so the decoration reaches the PUT
  even when the user changed nothing.

## Decision

Strip, on the client, in one pure helper (`stripProxyDecoration`), applied to
the item the form opens with and to the re-read `latest`. Reading from an
undecorated path is not possible (the app has no direct catalog URL), and a
server-side strip in the BFF cannot compare against an undecorated stored copy
either, would have to rewrite bodies from bearer push clients, and forwards the
original bytes today.

Injected is told from stored by the proxy's exact shape, and only when the
proxy's own `oidc` scheme entry is present (evidence the response was
decorated):

- drop `auth:schemes.oidc` when it is exactly `{type, openIdConnectUrl}` with a
  `.well-known/openid-configuration` URL; drop `auth:schemes` if it is then
  empty (an owner's other schemes survive);
- drop one trailing `"oidc"` from each link's `auth:refs` (an owner's own
  `oidc` ref stays: the proxy's is the duplicate); drop the key if empty;
- drop the v1.1.0 extension URL only if no other `auth:*` data remains on the
  document, its assets or its links, or another authentication-extension
  version is also listed.

Known limit: an owner-stored `auth:schemes.oidc` identical to the proxy's
entry cannot be distinguished from it and is dropped.

The same helper is applied to the collection form's `latest` and opening
document (same two lines, same cause).

## Tests (first, failing)

`app/src/__tests__/proxy-decoration.test.ts`: helper cases (item and
collection shapes, owner schemes survive, owner auth extension with its own
data survives, links, idempotent, undecorated input untouched, no mutation);
item merge: EO-only item read back decorated and saved untouched stores no auth
fields; owner-stored auth fields survive; `stacItemToForm` of a decorated item
shows no auth rows/panel. Collection merge equivalent.
