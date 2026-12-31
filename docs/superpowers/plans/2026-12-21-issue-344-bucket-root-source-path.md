# #344 bucket-root source path on S3

Tracking: #344

## Cause

`source_path: "/"` + `path_template` builds the prefix `/hrrr.20261214/conus/`
and the S3 adapter hands it to `list_objects_v2` unchanged. No S3 key starts
with `/`, so nothing lists. A partial-name `source_path` (`hrrr.`) lists, but
`relative_source_path` strips whole directories only, so the ledger keeps the
full key and the fetch path becomes `hrrr./hrrr.2026.../...`.

## Changes

1. **S3 adapter normalises keys.** One helper, `_key(path)`, drops leading `/`
   and is applied in every adapter method that takes a path (`list`, `get`,
   `put`, `delete`, `move`, `copy_object_from` destination, `copy_source`,
   `gdal_location`, `open`; `public_object_url` already does). SFTP/FTP are
   untouched: for them `/` is a real root-relative path.
2. **Config refuses a partial-name `source_path` with a `path_template`**:
   with a template, `source_path` must be `/` or end with `/`. Pipeline
   `parse_ingest_config` (`IngestConfigError`) and the app Zod `superRefine`,
   plus fixture cases in `tests/contract-fixtures/ingest-config.json`.
3. **A templated listing that matches nothing warns.** DISCOVER logs one
   WARNING (association id, prefix count, first prefix) when it listed one or
   more template prefixes and got zero entries. Entries filtered later by
   window or globs do not warn.
4. **Docs**: `docs/processes.md` bucket-root recipe; `docs/FEATURES.md` W-1 row
   states the trailing-slash rule.

## Tests (written first)

- S3 adapter: leading-slash path on list/get/put/delete/move/copy/open/gdal.
- DISCOVER: root + template prefixes, root without template, warning and
  its non-firing case; fetch path / reference href for a root association;
  SFTP keeps the leading `/`.
- Config rejection on both runtimes via the shared fixture; accepted
  bucket-root + template case.
