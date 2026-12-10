# #268: every time says its zone; the search range reads UTC; the preview shows what is saved

Tracking: #268. Follows #263/#264 (both edit forms take UTC and show the
local reading beneath). Rules: `project-conventions` (shared components are
the source of truth).

## Findings (verified on `main` at 27d81f8)

1. Search range: `SearchPage.tsx` uses bare `datetime-local` inputs and
   `new Date(value).toISOString()`, which reads the value in the browser's
   zone. True.
2. Cards: `ItemCard` and `CollectionCard` (both in `packages/shared`) print
   `toLocaleString()` / `toLocaleDateString()` with no zone. True. So do
   several other surfaces (table below).
3. Item JSON preview: `previewItem` in `ItemForm.tsx` is `formToStacItem`
   of the form values only. The form holds the time as a `datetime-local`
   string (`YYYY-MM-DDTHH:mm[:ss]`, no fraction, UTC), so the preview shows
   `2024-03-05T12:34:56Z` for a stored `2024-03-05T12:34:56.123456Z` or
   `...+02:00`. The save is already right (#254: `mergeItemEdit` keeps an
   untouched key as stored); only the preview skipped the merge.
4. #260 line "item form shows browser-local time while the collection form shows
   UTC": settled by #264 (both forms are UTC input plus local hint). Checked
   below; no remaining local-first input.

## Convention

Read-only times: UTC primary with an explicit `UTC` label
(`2024-03-05 12:34:56 UTC`; date-only places `2024-03-05 UTC`), the local
reading and the exact stored string in the `title` tooltip. Relative times
("5m ago") keep their text and gain the same tooltip. One formatter
(`packages/shared/src/lib/time-display.ts`) and one component
(`Timestamp`, shared) do all of it. Inputs: UTC with the `LocalTimeHint`
reading beneath (already so in both edit forms).

No surface is local-first: UTC-primary matches the inputs, so a value copied
from a card into a form means the same instant.

## Places

| Place | Today | Will be |
| --- | --- | --- |
| Search start/end inputs (`SearchPage`) | local, unlabelled | labelled UTC, `LocalTimeHint` beneath, sent via `datetimeLocalToRfc3339` (exact `Z`) |
| `ItemCard` (shared) | `toLocaleString()` | `Timestamp` UTC, tooltip local |
| `CollectionCard` (shared) | `toLocaleDateString()` | `UTC` date range, tooltip local/stored |
| `MapTooltip` | raw stored string | `Timestamp` |
| `CollectionMetadata` start/end | raw stored string | `Timestamp` |
| `ProcessDetailPage` run created | `toLocaleString()` | `Timestamp` |
| `ExtensionDetail` created/updated | `toLocaleString()` | `Timestamp` |
| `ImageDetailSheet` / `ImagesPage` exception expiry | `toLocaleDateString()` | `Timestamp` (date, UTC) |
| `ImageAdminActions` "Expires ..." | `toLocaleDateString()` | UTC formatter |
| `timeAgo` users: `ImageDetailSheet`, `ImagesPage`, `ProcessesPage`, `FlowsCard`, `AlertsCard`, `CubeSinkStatus` | relative text only | same text inside `Timestamp` (exact time + zone on hover) |
| `ItemForm` / `CollectionForm` inputs | UTC + local hint (#264) | unchanged |
| Item JSON preview | re-serialised time | `mergeItemEdit` against the stored item (what is saved) |
| `TimeSeriesChart` axis, `formatFrameLabel` (cube preview, map axis) | already `... UTC` | unchanged (justified: labelled) |
| `JsonViewer` / raw JSON | stored string | unchanged (the exact string, carries its own zone) |
| `DashboardPage` `toLocaleString()` | number formatting, not time | unchanged |

## Tests (written first)

- `time-display.test.ts`: UTC and local readings under `America/Denver`
  and `Asia/Kolkata`, DST edges, `+02:00`, sub-second, date-only, junk.
- `time-display-surfaces.test.tsx`: cards, `Timestamp`.
- `search-page.test.tsx` additions: UTC label and hint, request datetime is
  exact UTC, open-ended ranges, under a non-UTC `TZ`.
- Item preview: untouched `...123456Z` and `+02:00` values appear unchanged;
  an edited value appears as the new UTC value.
