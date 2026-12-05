# 09 — Manual edits as a parts dataset

## Status

Plan. Makes the manual-edit flow reuse-aware so a per-line edit recomputes only that
line. **Not yet implemented.** Depends on [03](./03-fanout-and-rootless-output.md)
(fan-out over input parts) and [05](./05-fragment-reuse.md) (the content-addressed
store: link / attach / launch). This plan is the concrete delivery of the
fast-iteration + concurrency scenario the architecture exists for: edit a flightline,
re-run, and edit/re-run another **while the first is still running**, without
recomputing or clobbering the first.

## Goal

A manual edit today is a **single `.diff.xyz` file** referenced by a save-point
step's `diff` parameter. One URL for the whole survey means: edit any line → that URL
changes → **every** fragment re-keys → full recompute (05's coarse rule). Make the
edit a **dataset with one diff part per edited line**, so editing `L050` changes only
`L050`'s part URL and re-keys only the `L050` fragment. Everything else — link,
attach, retry — then falls out of 05 with **no new reuse machinery**.

The only moving pieces are: (a) a **dataset-construction endpoint** so the frontend
can assemble a parts dataset from URLs it chooses (controlling reuse/replace/revert);
(b) the `diff` parameter referencing that **dataset** instead of a single file; (c)
the per-line diff being applied per fragment. Fan-out, narrowing, and the store do the
rest — a nested dataset reference inside a step is already discovered and narrowed per
part (`extract_dependencies` keys on `/datasets/{id}/` **at any depth**,
`process.py:137-182`).

## Today (confirmed in code)

- **Upload path:** `POST /projects/{id}/upload` (`backend/routers/uploads.py`
  `upload_file:103-162`) stores at `uploads/{upload_id}/{filename}`
  (`storage_service.get_upload_storage_url:100`) and returns `{id, filename, url}`
  (the auth-free `/files/...` URL). Frontend: `api.js uploadFile:497-512`.
- **The edit rides on a save-point step:**
  `deps/ymerflow-processing/.../filters/save_point.py`
  `save_intermediate_and_apply_diff:76-128`, param `diff: ManualEditUrl` — a
  `pydantic.AnyUrl` annotated `x-url-media-type: application/x-geophysics-xyz-model`
  (`:65-68`). The step emits the pre-edit snapshot as a save point and, when `diff` is
  set, the edited dataset for the next step.
- **The diff is sparse + sounding-indexed:**
  `.../filters/cull_manual_edits.py apply_manual_edits:161-307` reads a libaarhusxyz
  msgpack diff keyed by `flightlines.apply_idx` (global sounding indices) with
  `InUse_{channel}` arrays, `NaN` = "no override"; applies via `xyz.df_apply`
  (`:250`), provenance `STEP_CODE=33`. The diff covers the **whole survey** in one
  file.
- **Processing process:** `deps/aem-processes/.../yf_processing_process.py`
  `_PipelineProcess:339-459`; a process-level `diff` is already rejected (`:399-404`)
  — edits must ride on a save-point step. `fetch_step_inputs:186-277` downloads any
  URL-typed step param (the `diff`) to a local copy before the run.
- **Datasets have no create endpoint.** `backend/models/dataset.py Dataset:10-97` is a
  `parts` JSON blob `{files, parts}`; rows are only written by `_create_outputs`
  (`process.py:1315+`) and project import (`project_import_service.py:238`).
  `datasets.py` is read-only.
- **Manifest + slug:** `deps/aem-processes/.../dataset_utils.py` `write_info:235-246`
  (`info.json = {id, mime_type, dataset_name, files, parts}`); part slug is
  `slugify(str(fline), separator="_")` (`write_parts:208`) — the SDK's single
  part-naming path (alignment-by-construction, reuse.md).
- **Frontend save flow:** `ProcessContext.jsx saveAllDiffs:336-440` builds one diff per
  dirty dataset path (`buildDiffColumns`), serialises a msgpack diff
  (`inUseDiffs.js:260-281`), `uploadFile`s it (`:407`), and makes a new version with
  the step's `diff` set to the uploaded URL (`editedVersionRequest:429`). A step is a
  save point iff its `diff` schema carries the manual-edit media type
  (`inUseDiffs.stepIsSavePoint:150-155`).

## Design

### 1. New dataset-construction endpoint (manifest-only, no reconstruction)
`POST /projects/{id}/datasets` taking a **parts map of URLs**:

    { dataset_name?, mime_type, parts: { "<slug>": { files: { "<mime>": "<url>" } } } }

It writes **only the `info.json` manifest** (rootless — `parts` populated, no root
`files`), assigns a `dataset_id`, and inserts the `Dataset` row — **no bytes copied,
no server-side merge/reconstruction**. The URLs are whatever the caller supplies:
prior part URLs (→ link, write-once ≡ same bytes) or freshly uploaded ones. This is a
first-class "register a dataset from parts" capability; manual edits are its first
caller.

### 2. The frontend controls reuse / replace / revert
On save, the frontend (`saveAllDiffs`) partitions the edited soundings **by
flightline** (it has the line structure) and, for each touched line, uploads that
line's diff via the existing upload path. It then builds the parts map for the **new**
edit dataset:
- **reuse** — carry the previous edit dataset's URL for every untouched line (link);
- **replace** — point a re-edited line at its new uploaded URL;
- **revert** — omit the line's part (→ the fragment sees the edit input **empty** →
  passthrough).

Chaining is just "start from the previous edit dataset's parts map and swap entries",
so successive edits accumulate. It POSTs the map to §1, gets the new edit dataset's
`info.json` URL, and sets **that** as the save-point step's `diff`.

### 3. `diff` references a dataset, not a file
`ManualEditUrl` becomes a **dataset reference** — the edit dataset's `info.json` URL,
carrying the dataset marker (`x-format: dataset` + the manual-edit media type) so the
frontend renders the parts-dataset edit flow and the backend discovers it as a
dataset-valued parameter. Because the reference is a `/datasets/{id}/info.json` URL,
fan-out enumerates it and **narrows it per part** exactly like `input_data`: fragment
`L050` gets the edit dataset narrowed to its `L050` diff part, or **empty** if that
line has no edit.

### 4. Per-fragment diff application
`save_intermediate_and_apply_diff` / `apply_manual_edits` run **inside each fragment's
pipeline** on that fragment's narrowed inputs: the line's diff part is applied to the
line's survey data; an **empty** edit part is a no-op passthrough (the
"run() must handle an empty part" contract, reuse.md). No change to the diff math —
only its input is now one line's slice instead of the whole survey.

### 5. The scenario, realised
- Edit `L050` → new edit dataset (parts: `{L050}`) → re-run: survey parts unchanged,
  edit param changed only for `L050` → **only `L050`'s fragment re-keys and runs**;
  the rest link.
- Edit `L137` (chained): edit dataset parts `{L050 linked, L137 new}` → re-run:
  `L050`'s key unchanged (links), `L137` runs.
- Edit `L200` **while `L137` is still running**: `L200` launches; `L137`'s key is
  unchanged and **RUNNING** → **attaches** (05); the rest link. Neither run is
  duplicated or clobbered.

### 6. CLAUDE.md invariant retargets here
05's link-don't-copy review-invariant (index.md "Implementation note") now applies to
**the dataset-construction endpoint and its frontend callers** — the only place a
human chooses which URLs to reuse. Add the note pointing at §1/§2, not an SDK helper
(the store makes a producer-side helper unnecessary — process-output reuse is
coordinator-driven, edit-dataset reuse is frontend-driven here).

## Design decisions to confirm

1. **Diff keying within a part: `apply_idx` (per-line, local) vs. survey-global
   `sounding_id`.** A per-line diff keyed by local `apply_idx` is self-contained but
   fragile to re-indexing; keying by `sounding_id` (sounding-links) is narrowing-robust
   but adds that dependency to this plan. Recommend `sounding_id` **if** sounding-links
   is already present on the vehicle survey; else per-line `apply_idx`. Confirm.
2. **Where the per-line partition happens:** frontend-side in `saveAllDiffs` (it has
   the line structure and already builds the diff columns). Recommend frontend;
   confirm no backend splitting is wanted.
3. **Construction endpoint shape/auth:** `POST /projects/{id}/datasets` with the parts
   map (§1), membership-write-gated like other project writes. Confirm the route and
   whether it's general-purpose (any parts dataset) or edit-scoped (recommend
   general-purpose — edits are just the first caller).
4. **Backward compatibility (forward-only):** existing saved versions whose `diff` is
   a single-file URL keep working (the step still downloads and applies that file
   whole-survey) but get **no per-line reuse**. New edits produce parts datasets. No
   migration of historical edit files. Confirm this forward-only stance (consistent
   with 05's migration).
5. **Media-type / widget marker:** reuse `application/x-geophysics-xyz-model` on the
   now-dataset-valued `diff`, plus `x-format: dataset`, so `stepIsSavePoint`
   (`inUseDiffs.js:150`) and the dataset selector both still recognise it. Confirm the
   marker combination.

## Validation — against live local deployment

Prereq: 03 + 05 landed; the processing step fragmentable (03 vehicle). Drive via the
MCP server (CLAUDE.md rule 11).

1. **Edit one line:** on a 200-line survey, edit `L050` → the frontend builds an edit
   dataset with one `L050` diff part via the new endpoint; re-run → **exactly one
   fragment** (`L050`) runs, 199 link; merged output correct; billed one pod.
2. **Chained second edit:** edit `L137` → edit dataset links `L050`, adds `L137`;
   re-run → `L137` runs, `L050` links (its edit persists), rest link.
3. **Concurrent edit (attach):** while #2 is running, edit `L200` and re-run → `L200`
   launches, `L137` **attaches** to its in-flight fragment, rest link; both versions
   terminalise when the shared fragment finishes; no duplication/clobber.
4. **Revert:** remove `L050`'s edit (omit its part) → `L050`'s fragment re-keys to the
   un-edited input and passes through; output matches the pre-edit line.
5. **Endpoint is manifest-only:** confirm the construction POST writes just `info.json`
   (no part bytes copied) and that linked parts reference the prior URLs verbatim
   (byte-for-byte identical).
6. **Legacy diff still works:** an existing version with a single-file `diff` still
   applies correctly (forward-only), just without per-line reuse.

Pass = a one-line edit recomputes one fragment; chained edits accumulate; a mid-flight
edit attaches; revert passes through; the endpoint copies no bytes; legacy diffs
unaffected.

## Affected files

- `backend/routers/datasets.py` — new `POST /projects/{id}/datasets` (parts-map →
  manifest-only dataset); write-gated.
- `backend/models/dataset.py` — construct a `Dataset` row from a supplied parts map
  (reuse the `_create_outputs` parts-shape, without a storage scan).
- `deps/ymerflow-processing/.../filters/save_point.py` +
  `.../filters/cull_manual_edits.py` — `diff` consumes a (narrowed, possibly empty)
  per-line dataset part; empty = passthrough; diff keyed per decision 1.
- `deps/aem-processes/.../yf_processing_process.py` — the `diff` step param typed as a
  dataset reference (info.json URL) with the dataset marker.
- `frontend/src/ProcessContext.jsx` (`saveAllDiffs`) — partition edits by line, upload
  per-line diffs, build the parts map (reuse/replace/revert + chaining), POST to the
  construction endpoint, set the step `diff` to the new dataset.
- `frontend/src/datamodel/inUseDiffs.js` — build per-line diff parts; keep
  `stepIsSavePoint` recognition for the now-dataset-valued `diff`.
- `frontend/src/datamodel/api.js` — client for the construction endpoint.
- `CLAUDE.md` — the link-don't-copy review-invariant note pointing at §1/§2.

## Not doing

- No change to the diff **math** (`df_apply`, cull/enable, provenance) — only its input
  granularity changes.
- No migration of historical single-file diffs (forward-only; decision 4).
- No producer-side SDK link-don't-copy helper — the store handles process-output
  reuse; this endpoint handles edit-dataset reuse (supersedes 05 §7).
- No `parallelism`/batching or store mechanics changes — this plan only reshapes the
  edit input; 03/04/05 do the rest.
