# 02 — Rootless reader support

## Status

Plan. Implements the reader half of
[rootless-datasets.md](./architecture/rootless-datasets.md). **Not yet implemented.**
Independent of [01](./01-execution-model-fragments-and-batches.md) in principle
(touches the read path, not execution), but sequenced after it so the stack builds
linearly.

## Goal

Make the **whole read/reference path tolerate a dataset that has no root file** —
assemble the whole survey from its parts on demand, and stop assuming a non-null
root `url` — **before** any process emits such a dataset in
[03](./03-fanout-and-rootless-output.md). On today's rooted datasets every path is
unchanged (the root still exists and is used); the change only adds a fallback for
when it's absent.

Because no producer emits rootless datasets yet, this plan is validated with a
**synthetic rootless fixture** (an existing dataset with its root files removed).

## Today (confirmed in code)

- `Dataset.url` (`backend/models/dataset.py:49-70`) = the **root** file:
  `parts["files"][self.mime_type]`. Null-root is not handled.
- `DatasetSelector` (`frontend/src/jsoneditor/DatasetSelector.jsx:30,139,149`)
  commits `onChange(ds.url)` — the root file URL — and reverse-resolves a stored
  value by the `/datasets/{id}/` path segment (already dataset-id based, part-agnostic).
- Frontend "all" fetch assumes a root file in `metadata.parts.files`:
  - `dataset.js` `_fetchGeography("all")` (`:434-455`) →
    `_getPartMetadata("all").files["application/geo+json"]`;
  - `JsonDataset._fetchData("all")` (`:572-593`) → `metadata.files[mimeType]`;
  - `webxtile.js` `_startLoading` (`:231-257`) → `_getPartMetadata("all").files[mimeType]`,
    throws "No webxtile URL found" if absent.
- The **client-side merge primitives already exist**: `getParts()` (`:330`),
  `_mergePartGeographies` (`:472`), `_mergePartData` (`:624`), the XYZ merge
  constructor `_mergeXYZObjects` (`libaarhusxyz.js:188`), and the
  **merge-if-all-cached** branch in `getGeography("all")` (`:403-425`) and
  `fetchData("all")`.
- Backend per-part endpoints (`routers/datasets.py` `get_dataset_part_data:152`,
  `get_dataset_part_geography:222`) are **already path-based** and serve a part
  exactly like a root; only the `part_path==""`/root branches assume a root
  (`:177-183`, `:238`), and those are reached only via `get_dataset_data`/
  `get_dataset_geography` wrappers (`:128`, `:142`), which the frontend's "all" path
  does not call (it merges parts client-side). Per rootless-datasets.md the
  root-assuming endpoints "currently have no callers."

## The change — make "all" fall back to fetch-parts-and-merge

Today the merge path triggers **only if every part is already cached**
(`allPartsAvailable`). Generalize it: when the "all"/root fetch is requested and
**there is no root file** in the metadata, **fetch the missing parts, then merge** —
reusing the existing merge primitives. The root file is exactly the concatenation of
the parts (rootless-datasets.md), so this moves the same bytes, just as N part
requests + an in-browser merge.

### Frontend
- `dataset.js`:
  - `_getPartMetadata("all"/"")`: when the root node has no `files` (rootless),
    signal "no root" rather than returning an empty files map.
  - `getGeography("all")` / `fetchData("all")`: if no root file, drive the
    `getParts()` list to completion (await each part's geography/data, not just the
    all-cached case) and `_mergePartGeographies` / `_mergePartData` the results.
    Keep today's root-file fast path when a root exists.
  - `_fetchGeography` / `_fetchData`: only hit the root-file URL when it exists.
- `libaarhusxyz.js`: no change needed — `_mergeXYZObjects` already merges parts;
  just ensure the rootless "all" path routes through the merge constructor.
- `webxtile.js`: when there is no root tile, the **whole-survey view renders nothing**
  (graceful empty — no assembly, no special messaging); a **per-part** view loads that
  part's tile pyramid exactly as today (decision 1). No change to webxtile's root-tile
  LOD math (`_rootBounds`, `_lodLevel`) — it only ever runs against a single part's
  pyramid, never a synthesized whole.

### Backend
- `Dataset.url` (`dataset.py:49-70`): return `None` when there is no root
  (`"files"` absent / no `mime_type` entry). Ensure `to_dict` and every consumer
  tolerate `url is None` (search for `.url` consumers; the known one is
  `DatasetSelector`).
- Confirm the per-part endpoints need no change (they don't — path-based). Leave the
  root-assuming wrappers as-is (no callers); optionally have them 404 with a clear
  "dataset has no root; use a part or join" message instead of a KeyError.

### DatasetSelector
- Tolerate a dataset whose `url` is null: the selector must still be pickable. It
  currently commits `ds.url`; for a rootless dataset there is no root URL. The
  **stored-reference change to the `info.json` URL** belongs with the coordinator
  that reads the manifest, so it lands in [03](./03-fanout-and-rootless-output.md);
  here, just make the selector **render and not crash** when `url` is null (show the
  dataset by id/name; disable commit or commit a placeholder until 03 defines the
  reference). Confirm the interim behaviour.

## Design decisions to confirm

1. **webxtile scope — CONFIRMED: no whole-survey assembly; per-part works normally.**
   Viewing a rootless webxtile dataset **as a whole shows nothing** (there's no root
   tile to open — graceful empty, no special "needs join" messaging). Selecting a
   **part** loads that part's webxtile exactly like any other data type. So `webxtile.js`
   only needs to tolerate "no root → render nothing at the whole level" and keep
   working per-part; no browser-side tile assembly is built.
2. **DatasetSelector interim — CONFIRMED: tolerate null `url` now, defer stored-value
   to 03.** In 02, `DatasetSelector` must render a rootless dataset without crashing on
   a null `url`; *what value gets committed* stays as-is until 03 switches the reference
   to the `info.json` URL. Safe because no production process emits rootless datasets
   between 02 and 03 (only synthetic fixtures), so there is nothing to actually pick
   yet.
3. **Root-assuming endpoints — CONFIRMED: friendly 404.** `/dataset/{id}/data`,
   `/geography`, and the `part_path == ""` branches return a clear 404 ("dataset has no
   root — it is rootless; fetch a part") on a rootless dataset, rather than an opaque
   `KeyError`/500. Cheap, and fails legibly if a future caller hits them.

## Validation — synthetic rootless fixture against live local deployment

No producer emits rootless datasets yet, so build one by hand:

1. Run a normal process that produces a multi-flightline dataset (rooted). Confirm
   it views as a whole today.
2. **Make it rootless:** copy its `datasets/{id}/` dir to a new dataset id, **delete
   the `root.*` files**, and edit `info.json` to drop the top-level `files` key
   (keep `parts`). Register it (a throwaway `Dataset` row, or point an existing row's
   `parts` at the rootless copy).
3. **Before the fix:** the frontend "all" view fails / shows nothing (root file
   missing), `url` is a broken link, DatasetSelector may crash. Confirms the gap.
4. **After the fix:** the frontend assembles the whole survey from parts and renders
   it identically to the rooted original (geography + data); `Dataset.url` is null
   and nothing crashes; per-part views work; DatasetSelector renders the dataset.
5. **Regression:** the original **rooted** dataset still views via its root (fast
   path untouched); a normal rooted process is unaffected end-to-end.

Pass = rootless fixture is viewable as a whole and per-part, no crashes on null
`url`, and rooted datasets are byte-for-byte unchanged.

## Affected files

- `frontend/src/datamodel/dataset.js` — rootless "all" → fetch-parts-and-merge for
  geography and data; `_getPartMetadata`/`_fetchGeography`/`_fetchData` no-root
  handling.
- `frontend/src/datamodel/webxtile.js` — rootless handling per decision 1.
- `frontend/src/jsoneditor/DatasetSelector.jsx` — null-`url` tolerance.
- `backend/models/dataset.py` — `url` returns null when rootless; `to_dict`
  consumers tolerate it.
- `backend/routers/datasets.py` — (optional) friendly 404 on the root-assuming
  wrappers for rootless datasets.

## Not doing

- No producer of rootless datasets (→ [03](./03-fanout-and-rootless-output.md)).
- No change to what URL a dataset input stores (→ 03 defines the `info.json`
  reference).
- No join/export of rootless → rooted (→ [06](./06-join-concat.md)).
