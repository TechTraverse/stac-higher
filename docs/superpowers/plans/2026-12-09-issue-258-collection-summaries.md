# Collection form: keep extension panels' stray fields out of `summaries`

Tracking: #258

## Problem

`formToStacCollection` (`app/src/components/collections/CollectionForm.tsx`)
does `Object.assign(extSummaries, props)` with each extension panel's raw RJSF
output. The panel reports more than the extension's own fields (schema-envelope
keys like `type`/`properties`, blank defaults RJSF injects). #254 added
`panelProperties` (`app/src/lib/stac-api/itemEdit.ts`) for the item form.

## Approach

1. Reuse `panelProperties` unchanged (no copy, no edit to `itemEdit.ts`). Its
   `ITEM_LEVEL_KEYS` also bar `type`, `links`, `assets`, `id`, ... which are
   equally wrong inside `summaries`; `datetime`/`bbox` etc. are never summaries
   of an extension's own fields either.
2. `formToStacCollection` takes `opts` (`registry`, `schema`, `stored` = the
   stored summaries, `seeded`), as `formToStacItem` does, and passes them
   through. Without opts the prefix rule still applies, so existing callers and
   tests keep working.
3. Summaries differ from item properties: the collection form seeds EVERY
   extension panel with the whole `summaries` object (values are arrays, ranges
   or schemas, e.g. `eo:cloud_cover: {minimum, maximum}`), including keys no
   panel owns (`platform`, `gsd`, other extensions' keys). Filtering the output
   drops those from the built document, so `mergeCollectionEdit` merges
   `summaries` per key (like item `properties`): a changed key takes the form's
   value, a key the form showed and the user removed is removed, every other key
   stays as stored. An untouched save therefore never alters or drops a summary.
4. `seeded` = the keys of the stored summaries for extensions present when the
   form opened (none for one added later), so a schema default shown by a
   freshly added panel never overwrites a stored summary.
5. `loadedAsForm` gets the same opts so the baseline and the submit are built
   by the same rules.

## Tests (first)

- Real RJSF panel (projection fixture, as `item-extension-panels.test.tsx`):
  untouched save of a collection with extension summaries is byte-identical;
  a typed value lands in `summaries`; no `type`/`properties`/null padding.
- Unit: unowned summaries keys survive an edit of an owned key; clearing a key
  removes it; stored array/range/object values round-trip.
