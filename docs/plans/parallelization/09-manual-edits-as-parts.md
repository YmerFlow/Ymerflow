# 09 — Manual edits as a parts dataset

## Status

Plan. Makes the manual-edit flow reuse-aware so a per-line edit recomputes only that
line. **Not yet implemented.** Depends on [03](./03-fanout-and-rootless-output.md)
(fan-out over input parts) and [05](./05-fragment-reuse.md) (the content-addressed
store: link / attach / launch). Reference: [reuse.md](./architecture/reuse.md)
(part alignment-by-construction and the empty-part contract). This plan is the concrete delivery of the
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
  part-naming path (alignment-by-construction, [reuse.md](./architecture/reuse.md)).
- **Frontend save flow:** `ProcessContext.jsx saveAllDiffs:336-440` builds one diff per
  dirty dataset path (`buildDiffColumns`), serialises a msgpack diff
  (`inUseDiffs.js:260-281`), `uploadFile`s it (`:407`), and makes a new version with
  the step's `diff` set to the uploaded URL (`editedVersionRequest:429`). A step is a
  save point iff its `diff` schema carries the manual-edit media type
  (`inUseDiffs.stepIsSavePoint:150-155`).

## Design

### 1. New dataset-construction endpoint (manifest-only, no reconstruction)
`POST /projects/{id}/datasets` whose body is the **client-facing dataset
representation** — the same `parts`/`files` map the read side serves via
`Dataset.to_dict` (`{ dataset_name?, mime_type, parts: { files?, parts: { "<slug>": {
files: { "<mime>": "<url>" } } } } }`). So construction is symmetric with reading:
**GET a (rootless) dataset's representation → modify the parts map → POST it back**.
It is the **write-side inverse of the read path**:
- writes **only the `info.json` manifest** (rootless — `parts` populated, no root
  `files`), assigns a fresh `dataset_id`, inserts the `Dataset` row — **no bytes
  copied, no server-side merge/reconstruction**;
- **server-owned fields are re-minted/ignored** (`id` fresh, `process_id`/
  `process_version_id` null — it is user-constructed, not a process output), so a
  caller can round-trip a whole `to_dict` blob;
- **URL translation mirrors the read path**: incoming `/files/...` HTTP URLs are
  translated back to storage URLs on write (inverse of `storage_url_to_http_url`), so
  the stored `info.json` matches every other dataset on disk.

The URLs are whatever the caller supplies: prior part URLs (→ link, write-once ≡ same
bytes) or freshly uploaded ones. It is a first-class, **general-purpose** "register a
dataset from its representation" capability; manual edits are its first caller.

### 2. The frontend controls reuse / replace / revert
On save, the frontend (`saveAllDiffs`) partitions the edited soundings **by
flightline** (it has the line structure) and, for each touched line, builds that
line's diff **against that line's part XYZ** (so `apply_idx` is positional within the
part — see decision 1) and uploads it via the existing upload path. It then builds the
parts map for the **new** edit dataset:
- **reuse** — carry the previous edit dataset's URL for every untouched line (link);
- **replace** — point a re-edited line at its new uploaded URL;
- **revert** — omit the line's part (→ the fragment sees the edit input **empty** →
  passthrough).

Chaining is just "start from the previous edit dataset's parts map and swap entries",
so successive edits accumulate. It POSTs the map to §1, gets the new edit dataset's
`info.json` URL, and sets **that** as the save-point step's `diff`.

### 3. `diff` references a dataset, not a file (in the new aem-processes code)
In the **new** aem-processes code, the save-point step's `diff` becomes a **dataset
reference** — the edit dataset's `info.json` URL — typed `x-format: dataset` and
**requiring the xyz-diff mime type** (decision 5; an edit dataset is a dataset whose
main `mime_type` is an xyz-diff). That makes the frontend render the parts-dataset edit
flow and filter the selector to edit datasets, and the backend discover it as a
dataset-valued parameter. Because the reference is a `/datasets/{id}/info.json` URL,
fan-out enumerates it and **narrows it per part** exactly like `input_data`: fragment
`L050` gets the edit dataset narrowed to its `L050` diff part, or **empty** if that
line has no edit. The **old** code keeps `diff` as a single-file `ManualEditUrl`
(whole-survey, no fan-out); the two forms are selected by which environment/code a
process version pins (decision 4), and the UI branches on the schema it gets for that
environment.

### 4. Per-fragment diff application
`save_intermediate_and_apply_diff` / `apply_manual_edits` run **inside each fragment's
pipeline** on that fragment's narrowed inputs: the line's diff part is applied to the
line's survey data; an **empty** edit part is a no-op passthrough (the
"run() must handle an empty part" contract, [reuse.md](./architecture/reuse.md)). Because `apply_idx` is
positional in the part the diff was built against (decision 1), it lines up by
construction — **the diff format, column name, and libaarhusxyz application function
are unchanged**; only the input is now one line's slice instead of the whole survey.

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

1. **Diff keying within a part — CONFIRMED: unchanged `apply_idx`.** `apply_idx` is
   just the sounding's **positional index in the XYZ the diff was built against**, so
   the frontend builds each per-line diff **against that line's part XYZ** and it lines
   up by construction when the fragment applies it to the same part. **No new keying,
   no `sounding_id`, no sounding-links dependency** — the diff format, the column name,
   and the libaarhusxyz application function (`xyz.df_apply`, all internal) are
   **unchanged**.
2. **Where the per-line partition happens — CONFIRMED: frontend-side** in
   `saveAllDiffs` — it already has the line structure and the snapshot data, and it
   builds each line's diff against that line's part (which is what makes #1 line up).
   No backend splitting.
3. **Construction endpoint — CONFIRMED: general-purpose `POST /projects/{id}/datasets`,
   body = the client dataset representation** (write-side inverse of `to_dict`, §1),
   membership-write-gated. Validation is **light**: referenced URLs must resolve under
   the project's own storage (reject cross-project/arbitrary URLs); no byte I/O. Fresh
   `dataset_id`, process fields null, HTTP→storage URL translation on write.
4. **Backward compatibility — CONFIRMED: environment-versioned, no migration.** The
   diff form is a property of the **aem-processes code in the environment**, not a
   global switch: **old environment → old code → single whole-survey diff → no
   fan-out** (behaves exactly as today); **new environment → new code → per-line
   parts-dataset diff → fan-out + reuse**. The two coexist because they are coupled —
   a legacy whole-survey diff only ever runs on old code (which never narrows), and new
   code only ever gets the new parts form, so the `apply_idx` frames always match. The
   **UI handles both**, branching on the save-point's `diff` **schema** (from the
   environment's process-type schema). There is **no automatic upgrade** and **no
   conversion of historical diffs** — moving to the new form is the user deliberately
   switching the process's environment to a new aem-processes version.
5. **Marker — CONFIRMED: `x-format: dataset` requiring the xyz-diff mime type.** The
   `diff` becomes a dataset param using the **existing required-mediatype key** on
   `x-format: dataset` (what `DatasetSelector.targetMediatypes` already filters on); an
   **edit dataset is a dataset whose main `mime_type` is an xyz-diff**. No bespoke
   save-point marker — `stepIsSavePoint` keys on "the `diff` param is a dataset
   requiring the xyz-diff mime type". **Prerequisite cleanup:** give xyz diffs a
   **distinct main mime type**, separate from models and data (today
   `application/x-geophysics-xyz-model` conflates diff and model) — so the selector can
   filter edit datasets apart from model/data datasets. Confirm the exact diff
   mime-type string and the required-mediatype schema key name against the code.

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
6. **Legacy diff on the old environment:** a version pinning the old aem-processes
   environment still applies its single-file whole-survey `diff` correctly (old code,
   no fan-out) — unchanged from today; switching that process to the new environment
   is what moves it to the per-line parts form (no auto-conversion).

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
- `deps/ymerflow-processing/.../filters/save_point.py` — in the new code, `diff` typed
  `x-format: dataset` requiring the xyz-diff mime type (decision 5) instead of a
  single-file `ManualEditUrl`.
- **xyz-diff mime type** (decision 5 prerequisite) — introduce a distinct main mime
  type for xyz diffs, separate from models and data, wherever dataset mime types are
  assigned/declared (`dataset_utils.py` writers, the process output/mime plumbing, and
  the frontend media-type constants in `inUseDiffs.js`). The construction endpoint sets
  the edit dataset's `mime_type` to this type.
- `frontend/src/ProcessContext.jsx` (`saveAllDiffs`) — partition edits by line, build
  each line's diff against its part, upload them, build the parts map
  (reuse/replace/revert + chaining), POST to the construction endpoint, set the step
  `diff` to the new dataset.
- `frontend/src/datamodel/inUseDiffs.js` — build per-line diff parts; `stepIsSavePoint`
  keys on "the `diff` param is a dataset requiring the xyz-diff mime type"; branch the
  single-file (old schema) vs parts-dataset (new schema) edit flow.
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
