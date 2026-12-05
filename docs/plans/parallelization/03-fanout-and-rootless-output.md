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

### 1. Fragmentable declaration
A process type declares `fragmentable = True` (class attribute / an entry in its
registered schema metadata). Non-declaring types are the degenerate single-root-
fragment case from 01 — **no code path forks for them**; they are simply a fan-out
that yields one `root` fragment.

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
- **Protocol change:** the batch pod receives an **ordered list** of per-fragment
  parameter sets (each `{part_path, parameters}`) instead of a single
  `PARAMETERS_JSON` — e.g. a new `FRAGMENTS_JSON` env var (degenerate =
  single-element list, which is how 01's non-fragmentable processes run too, so the
  loop is uniform). The runner loops, calling `process_class.run(...)` once per
  fragment through the existing `localize_urls` machinery, unchanged.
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

### 5. `DatasetWriter` split: per-part write + marker
`DatasetWriter` today writes root + all parts + one complete `info.json`. Refactor so
a fragmentable process writes **one part** and its **`index.json` marker**:
- Add a mode (or a sibling writer) that, given one part's slug + data, writes
  `parts/<slug>.*` and `parts/<slug>.index.json` (the marker), and writes **no
  root**. The shared `dataset_id` and the identity scalars (`id`, `dataset_name`,
  `mime_type`) are supplied by the coordinator as the **merge base** so they exist
  even with no root fragment (version-fragments.md "Shared dataset identity").
- The existing whole-dataset `write()` path stays for non-fragmentable processes
  (root + parts + complete info.json), so nothing regresses.
- The `write_part` slug rule (`slugify(str(line_id))`) is unchanged and is the SDK's
  single part-naming code path (reuse.md relies on this alignment-by-construction).

### 6. Backend: recursive merge → canonical `info.json`
- After the batch reaches a terminal state and every fragment is DONE, the backend
  performs a **dumb recursive JSON merge** of all fragment markers
  (`parts/<slug>.index.json` + `root.index.json` if any) into the dataset `info.json`
  (version-fragments.md "Output layout and assembly"): dicts union key-by-key; a leaf
  **conflict is a hard error** (signals a bug). The merge base carries the identity
  scalars. A rootless dataset is just the case where no root marker contributed, so
  the top-level `files` key is absent.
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

1. **Runner protocol:** `FRAGMENTS_JSON` list env var (recommended, uniform for the
   degenerate case) vs. keeping `PARAMETERS_JSON` for single and adding a list only
   for fragmentable. Recommend the uniform list.
2. **`DatasetWriter` shape:** add a `write_part_fragment(...)` entry point on
   `DatasetWriter` vs. a thin sibling writer. Recommend a method on `DatasetWriter`
   so the single slug/stats/geojson logic stays in one place.
3. **Which process type is the first fragmentable vehicle** for validation. Recommend
   the **processing** step (`yf_processing_process.py` / `processing_process.py`) —
   it maps cleanly per flightline and is on the fast-iteration hot path. Inversion
   (LCI) is the second; SCI inversion waits for grid-split (07/08).
4. **Merge-base provenance:** coordinator supplies `{id, dataset_name, mime_type}`.
   Confirm it writes a tiny `info.base.json` the merger seeds from, vs. passes them
   in-process. Recommend in-process (no skeleton file), per the architecture.
5. **Empty-part semantics** for the chosen vehicle: what a fragment does when one of
   its inputs has no part by that name (the process author's call per reuse.md).
   Confirm for the processing step.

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
