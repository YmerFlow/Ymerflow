# 03 — Fan-out and rootless output

## Status

Plan. Implements the fan-out/assembly core of
[version-fragments.md](./architecture/version-fragments.md) and the producer half of
[rootless-datasets.md](./architecture/rootless-datasets.md). **Not yet implemented.**
Depends on [01](./01-execution-model-fragments-and-batches.md) (fragment/batch model)
and [02](./02-rootless-reader-support.md) (so the rootless output it produces is
viewable). **Reuse is deliberately out of scope** here (→
[05](./05-fragment-reuse.md)): every fragment runs every version. **Parallelism is
out of scope** here (→ [04](./04-parallelism-batching.md)): one batch, one pod loops
all fragments.

## Goal

Let a process declare itself **fragmentable**. For such a process, a version **fans
out into one `VersionFragment` per input part**; a single pod loops over the
fragments, each calling `run()` for its part and writing its slice of the output plus
an **atomic per-fragment `index.json` marker**; the backend **recursively merges** the
markers into the canonical dataset `info.json`, producing a **rootless** dataset.
Non-fragmentable processes keep the single-root-fragment path from 01, unchanged.

Here every fragment **runs** (no store, no reuse) and writes beside the version's
dataset dir. [05](./05-fragment-reuse.md) relocates both the data files and the
`index.json` marker into the content-addressed store at `fragments/{hash}/` and adds
link/attach/launch resolution; the merge, manifest and rootless shape below are
otherwise unchanged by that move.

## Today (confirmed in code)

- The runner receives one `PARAMETERS_JSON` and calls `process_class.run(...)`
  **once** (`ymerflow_runner/runner.py:62-139`), writing a version-level completion
  marker `processes/{id}/{version}/info.json` on success (`:160-163`).
- A process resolves dataset-URL params via `localize_urls`
  (`aem-processes/.../utils.py:98-141`) — any `"://"` string is downloaded with
  fsspec; the process is handed concrete **file** URLs.
- `DatasetWriter` (`aem-processes/.../dataset_utils.py`) writes `root.*`, `parts/<slug>.*`,
  and a **complete** `info.json` `{id, mime_type, dataset_name, files, parts}` in one
  `write()` (`:78-83`, `write_info:235`). Part slug = `slugify(str(line_id))`
  (`write_parts:199-210`). There is **no per-part marker / merge** today.
- `_create_outputs` (`backend/models/process.py:1315`) scans
  `processes/{id}/{version}/datasets/*/` and reads each complete `info.json` into a
  `Dataset.parts` = `{files, parts}` row.
- Dataset inputs are referenced by the **root file URL** (`Dataset.url`), and
  `extract_dependencies` (`process.py:137-182`) keys on the `/datasets/{id}/` path
  segment (part-agnostic).

## Design

### 1. Fragmentation capability (three-way) + per-run mode parameter
A process type declares its **fragmentation capability** — one of:
- **whole-only** — only ever runs on the whole dataset (one `root` fragment); the
  default for existing types, preserving today's behaviour (e.g. grid-split, join,
  whole-survey consumers);
- **parts-only** — only ever runs per part (always fans out);
- **either** — supports both, and the per-run choice is exposed as a **process
  parameter** (a boolean, e.g. `per_part`) among the process's params — **not** in the
  resource panel.

Both modes reduce to the **same** fan-out machinery: whole-only yields one fragment at
the `root` part; per-part yields one fragment per input part. **No code path forks** —
it's only *how many* fragments the fan-out yields. The capability is a **type**
property; the mode (when `either`) is a **per-run parameter** that lives in the spec
doc, so it's part of the content key (toggling whole↔parts re-keys everything, 05).
This is distinct from **concurrency `P`** (how many parts run at once), which is a
resource-panel field (04).

### 2. Input reference = `info.json` URL (the manifest)
Per [rootless-datasets.md "The `url` field"](./architecture/rootless-datasets.md), a
dataset input is referenced by its **`info.json` URL**
(`/files/.../datasets/{id}/info.json`), uniformly for rooted and rootless datasets:
- it always exists (no null root to handle);
- it embeds the dataset id, so `extract_dependencies` resolves it unchanged (it
  already matches any file under `/datasets/{id}/`);
- it **is the manifest** the coordinator reads to enumerate parts and narrow each
  fragment to its part's file URL(s).

Changes: `Dataset.url` (or a new `info_url`) exposes the `info.json` URL;
`DatasetSelector` commits that instead of the root file URL (completing the 02
interim); the pod still receives concrete **data-file** URLs after the coordinator's
narrowing (below), so `localize_urls` and every `run()` are **unchanged**.

### 3. Fan-out (the coordinator, in `run_task`)
Replacing "build one Job" for a fragmentable version:
- **Enumerate parts:** for each dataset-valued parameter, read its `info.json`
  manifest; the fragment universe is the **union of part names** across all dataset
  parameters (see [reuse.md "fragment universe"](./architecture/reuse.md); the
  union/missing-is-empty rules are defined there and consumed here without reuse).
- **Per fragment, narrow inputs:** build the fragment's effective parameters by
  substituting each dataset parameter with **that part's file URL(s)** from the
  manifest (or empty if that input has no such part). The whole-dataset `root` part
  gives the degenerate single-fragment params with no special logic.
- Create one `VersionFragment` per part. In this plan **all** fragments run (no
  reuse) and go into **one `Batch`** (one pod); multi-batch is 04.

### 4. Runner: loop over a fragment list + atomic `index.json` marker
- **Protocol change:** `PARAMETERS_JSON` carries either a **bare fragment** (the
  single/non-fragmented case — today's exact payload, so an **old-environment runner
  reads it unchanged**) or an **ordered list** of per-fragment parameter sets (each
  `{part_path, parameters}`) for fan-out. The new runner normalizes
  (`if not isinstance(p, list): p = [p]`) and loops, calling `process_class.run(...)`
  once per fragment through the existing `localize_urls` machinery, unchanged. Keep the
  `PARAMETERS_JSON` variable name (a rename would hide the single-case payload from old
  runners).
- **Each fragment writes only its slice** of the dataset dir and its **`index.json`
  marker beside its data** (version-fragments.md "Output layout and assembly"):
  - a line fragment `L050` → `parts/L050.index.json` =
    `{ "parts": { "L050": { "files": {…} } } }`;
  - the root fragment (degenerate) → `root.index.json` = `{ "files": {…} }`.
  (05 relocates these to `fragments/{hash}/index.json`; the marker content is the
  same.)
- **The marker is the commit marker:** written **last** (after all its part files
  are durably written) and **atomically** (temp-then-rename). This is a hard
  requirement on every fragmentable `run()`. A crash can then only ever *drop* a
  marker, never leave a premature one — which is what makes "absent marker ⟹
  FAILED" sound.
- Per-pod setup (credential re-mint + refresher subprocess) runs **once per pod**,
  not per fragment (one refresher for the batch).
- A fragment whose `run()` raises is logged (traceback to pod logs, never swallowed)
  and **skipped**; the pod continues. It writes no marker → it is FAILED.

### 5. `DatasetWriter`: per-part write + marker (`write_part_fragment`)
`DatasetWriter` today writes root + all parts + one complete `info.json`. Add a
`write_part_fragment(...)` method (03 #2) so a fragmentable process writes **one part**
and its **`index.json` marker**:
- given one part's slug + data, write `parts/<slug>.*` and `parts/<slug>.index.json`
  (the marker), **no root**. The marker carries both the dataset-level **metadata
  scalars** (`id`, `mime_type`, `dataset_name` — written by the process's `run()`, as
  the whole-dataset `write()` already does) **and** this part's `files` entry. The
  backend supplies **nothing** — it knows no process specifics.
- The existing whole-dataset `write()` path stays for non-fragmentable processes
  (root + parts + complete info.json), so nothing regresses.
- The `write_part` slug rule (`slugify(str(line_id))`) is unchanged and is the SDK's
  single part-naming code path (reuse.md relies on this alignment-by-construction).

### 6. Backend: generic merge → canonical `info.json`
- After the batch reaches a terminal state and every fragment is DONE, the backend
  performs a **generic, process-agnostic merge** of the fragments' markers
  (`parts/<slug>.index.json` + `root.index.json` if any) into the dataset `info.json`:
  **copy the metadata scalars (`id`, `mime_type`, `dataset_name`) from the *first*
  fragment's marker, then union the `files`/`parts` maps from *all* markers** (part
  keys are distinct by construction, so the union has no collisions). The backend reads
  and copies opaque JSON — it does **not** know or supply any scalar. A rootless
  dataset is just the case where no root marker contributed, so the top-level `files`
  key is absent.
- This **replaces/extends** `_create_outputs`' single-`info.json` read: the backend
  now assembles `info.json` from the markers first (metadata-only, JSON, no part
  bytes — stays within the lightweight-coordinator rule), then creates the `Dataset`
  row as today.

### 7. Fragment state from artifact
A fragment's state is derived from its **marker's presence** once the batch pod is
terminal: marker present → DONE; absent → FAILED. This (not the pod exit code) is
what lets one pod carry many fragments — one failing fragment doesn't condemn its
batch-mates. The version rolls up via 01's `recompute_state`. (In 01 the degenerate
fragment derived state from the pod status; here that generalizes to marker
presence. Keep both consistent: a single-fragment pod's marker presence == its
success.)

## Design decisions to confirm

1. **Runner protocol — CONFIRMED: `PARAMETERS_JSON` carries a fragment *or* a list of
   fragments; the new runner normalizes.** The single/non-fragmented case is sent as a
   **bare top-level fragment** (exactly today's payload) so an **old-environment runner
   reads it unchanged** — the back-compat requirement. Fan-out sends a **list** of
   per-fragment `{part_path, parameters}`. The new runner coerces with
   `if not isinstance(p, list): p = [p]` and then loops, so one code path handles both
   and nothing breaks for old environments. (Keep the `PARAMETERS_JSON` variable — a
   rename would hide the single-case payload from old runners.)
2. **`DatasetWriter` shape — CONFIRMED: a new `write_part_fragment(...)` method on the
   existing `DatasetWriter`** (not a sibling class), so the single slug/stats/geojson
   logic stays in one place; the existing whole-dataset `write()` is kept for
   non-fragmentable producers. The method is **prefix-parameterized** so the same code
   writes beside the version dataset dir in 03 and into `fragments/{hash}/{batch_id}/`
   once 05 relocates it.
3. **First fragmentable vehicle — CONFIRMED: the ymerflow-processing step**
   (`yf_processing_process.py` / `_PipelineProcess`) — maps cleanly per flightline, on
   the fast-iteration hot path, and the same vehicle [09](./09-manual-edits-as-parts.md)
   builds on. LCI inversion is the natural second; SCI inversion waits for grid-split
   (07/08).
4. **Merge is generic and process-agnostic — CONFIRMED.** The backend knows **nothing**
   about any process type and supplies **no** scalars. The merge **copies the metadata
   scalars (`id`, `mime_type`, `dataset_name`) from the first fragment's `index.json`**,
   then **unions the `files`/`parts` maps from all fragments' markers**. The scalars
   are written by the process's `run()` into each marker; no coordinator merge-base, no
   `info.base.json` skeleton.
5. **Empty-part semantics — CONFIRMED: already handled.** The processing pipeline
   already treats a **null/absent edit dataset as "no edit applied"**. So when a line
   has no edit part, narrowing produces a **null** edit parameter for that fragment and
   the pipeline is a no-op/passthrough for it — **no new handling needed**, and this is
   fine everywhere. (Narrowing represents "this input has no part by this name" as a
   null value for that parameter.)

## Validation — fragmentable process end-to-end against live local deployment

Prereq: 01 + 02 landed. Make the processing step fragmentable (decision 3).

1. **Single-part / degenerate regression:** run the fragmentable processing step on a
   **single-flightline** (or line-less) dataset → one `root` fragment, one pod, one
   `run()`; output is a normal **rooted** dataset identical to today (the degenerate
   path still writes a root). Confirms non-fragmentable behaviour is preserved.
2. **Multi-flightline fan-out:** run it on a 10+ flightline survey → 10+ fragments in
   one pod (sequential), each writes `parts/<slug>.*` + `parts/<slug>.index.json`; the
   backend merges the markers into one `info.json` with all parts and **no root**
   (rootless). The `Dataset` row's `parts` has `parts` populated and `files`
   absent/empty.
3. **Viewable (uses 02):** the rootless output renders as a whole in the frontend
   (parts merged client-side) and per-part; `url` is null and nothing crashes.
4. **Marker-as-commit-marker:** kill the pod mid-run (e.g. deadline) after some
   markers are written → the completed fragments are DONE (their markers present),
   the rest FAILED (no marker); the version is FAILED; **no marker points at a
   truncated part** (atomic-last invariant). Re-running (a new version) reproduces
   the full output.
5. **One refresher per pod:** on a short-lived-credential backend, confirm exactly
   one refresher subprocess per pod regardless of fragment count.
6. **Conflict is loud:** (unit) feed the merger two markers asserting different leaf
   values → hard error, not silent resolution.

Pass = fan-out produces a correct rootless dataset, viewable via 02, with
commit-marker semantics and single-fragment regression intact.

## Affected files

- `deps/Ymerflow-process-sdk/ymerflow_runner/runner.py` — fragment-list protocol +
  per-fragment `run()` loop + skip-on-error; one refresher per pod.
- `deps/aem-processes/aem_processes/dataset_utils.py` — per-part write + atomic
  `index.json` marker (`write_part_fragment`); keep whole-dataset `write()`.
- The chosen first fragmentable process type (decision 3) — declare `fragmentable`,
  handle empty parts.
- `backend/models/process.py` — fan-out in `run_task` (enumerate parts from input
  manifests, narrow per fragment, create fragments, one batch); recursive marker
  merge replacing/extending `_create_outputs`; fragment-state-from-marker.
- `backend/models/dataset.py` — expose the `info.json` URL as the input reference.
- `frontend/src/jsoneditor/DatasetSelector.jsx` — commit the `info.json` URL.

## Not doing

- No reuse / link-don't-copy — every fragment runs every version (→
  [05](./05-fragment-reuse.md)).
- No `parallelism` — one batch, one pod (→ [04](./04-parallelism-batching.md)).
- No `grid-split` / `join` (→ [06](./06-join-concat.md), [07](./07-grid-split.md),
  [08](./08-join-blend-and-sci.md)).
