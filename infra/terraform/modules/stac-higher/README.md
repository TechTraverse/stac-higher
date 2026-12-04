# stac-higher

The composition module: one call that stands up the AWS side of a stac-higher
deployment and emits the values the Helm chart needs.

## What it composes

Always: `kms`, `storage` (platform bucket), `secrets`, `registry`, `database`,
`identity`. Optional: `cognito` (`enable_cognito`) and `demo-destination`
(`enable_demo_destination`). Optional modules use `count`; their outputs are
`null` when off, and their `helm_values` sections are omitted (never null).

## Permissions boundary

`permissions_boundary_arn` (default `null`) is passed to `identity`,
`registry` and `demo-destination`, and becomes the permissions boundary of
every IAM principal the composition creates: the four workload roles, the
process-run role, the ECR repository-creation role and the demo destination's
user. Set it when the account refuses IAM role or user creation without a
boundary. The boundary must allow everything those principals' policies
grant; an action it omits fails at run time as AccessDenied, not at apply.
The process-run role's per-run session policy narrows the boundary further,
never widens it. No module creates a service-linked role.

## `helm_values`

The `helm_values` output (and `helm_values_yaml`) is the contract with the
chart. Its keys are fixed; see `infra/terraform/README.md`. Service-account and
namespace names are passed through so the chart renders exactly the names the
Pod Identity associations (or IRSA trust policies) are bound to.

## `app_url` derivations

`app_url` must be `https://host[:port]` with no path or trailing slash. From it:

- bucket CORS origins default to `[app_url]` (`cors_allowed_origins = null`;
  an explicit `[]` means no CORS);
- Cognito callback URLs default to `["<app_url>/api/auth/callback"]` and
  logout URLs to `["<app_url>/"]`;
- `helm_values.publicUrls.app` is `app_url`.

## Database major-version upgrades

`db_engine_version` pins the PostgreSQL major (default `"17"`). To move to a
new major, raise it and set `db_allow_major_version_upgrade = true` in the same
apply; RDS refuses a major bump without the flag. The parameter-group family
follows `db_engine_version`. Set the flag back to `false` afterwards.

## External Secrets policy

`external_secrets_policy_json` is an IAM policy that reads the ten platform
secrets, the RDS-managed master secret and (when enabled) the demo destination
secret, and decrypts them with the platform key through Secrets Manager only.
The deployment attaches it to the External Secrets Operator's role (this
module does not create that role).
