# #124: collection edit merges providers and links per entry; preview shows the save

Issue: #124 (follow-up from #102 / PR #117). Rules: `project-conventions`
(forms). No backend change, no migration, no contract fixture.

**Goal:** an edit to one provider or link no longer strips the fields the
form's Zod schemas don't know from every entry; the JSON preview shows the
document a save sends; the re-read/`PUT` race is recorded, not scoped.

## Findings that shaped the plan (verified on `main` at 8a3561d)

- `mergeCollectionEdit` treated `providers` and `links` as plain keys: any
  change took the form's whole array. `stacProviderSchema` /
  `stacLinkSchema` strip unknown fields, so every entry lost them.
- **The collection form has no links editor.** Links ride through form state
  and are stripped the same way on both sides of the comparison, so they
  always compare unchanged and the stored list wins. The links merge is a
  guard for a future editor; it shares the providers code (decided: option A).
- `stacCollectionToForm` fills a provider's missing `description`/`url`/
  `roles` with `""`/`[]`, so a naive overlay would write those blanks.
- The preview rendered `formToStacCollection(watch())`, unparsed, so on an
  edit it hid every key the form doesn't build.

## Changes

1. `collectionEdit.ts`: `mergeEntries(loaded, edited, latest, kind)`. An
   untouched list is the stored list. Otherwise follow the form's order; pair
   each form entry with its loaded entry by identity (`name`; `href`+`rel`),
   else by position; base it on that entry's stored copy by identity.
   Unchanged → stored copy; changed → form fields over the stored copy, owned
   fields left empty removed; unpaired → new. Stored entries another writer
   added are kept at the end. An edited providers list that ends empty is
   dropped.
2. `CollectionForm.tsx`: `buildPreview` parses the values like a submit and,
   on an edit, merges against the document as loaded (no re-read).
3. `docs/ISSUES.md` I-201 records the race; `docs/serving.md` describes the
   per-entry merge and the preview.

## Known limits

- An entry whose identity the user changed is paired by position. Renaming a
  provider after removing an earlier one can pair it with the wrong stored
  copy, which would carry that copy's unknown fields.
- The preview merges against the copy loaded when the page opened; the save
  merges against a fresh re-read, so a publish while the form is open can
  make them differ.

## Gates

`npm run verify`. New tests in `collection-edit-merge.test.ts`.
