# Plan 10 — Dataset parameters have one canonical form: `info.json`; the backend resolves to `.msgpack` at launch

## Status

Proposed — for discussion. Not yet approved for implementation.

## Problem

A `x-format: dataset` parameter can today be committed in **two different URL forms**:

- a **root data-file** URL — `…/datasets/{id}/root.msgpack` (the legacy whole-dataset
  reference; what a pre-fan-out `run()` opens directly with fsspec), and
- an **`info.json` manifest** URL — `…/datasets/{id}/info.json` (the fannable reference
  the coordinator reads to enumerate parts).

The schema tag `x-format: "dataset"` is identical for both, so nothing — neither the
frontend emitting the value nor the coordinator consuming it — can tell which form a
field holds or which it wanted. The fan-out coordinator keys *only* on `info.json`
(`_is_info_json_url`, `backend/models/process.py:38-49`): a root-file param is treated as
a non-fannable whole-dataset input and silently rides through fan-out **un-narrowed**.

The concrete failure (full write-up:
`docs/bugs/fanout-collapses-to-edit-dataset-parts-when-input-is-root-file-url.md`): a
processing block whose `input_data` is a root-file URL, re-run with a manual edit (whose
`diff` is an `info.json` dataset), fans out over **only the diff's** parts while the real
survey input passes through whole — producing a rootless, single-part output that contains
the entire survey mislabelled as one line. Silent data corruption; the version completes
`done`.

Two of the three entry points produce the fan-out-breaking root-file form, and the MCP
`get_dataset` docstring actively recommends it:

| Entry point | Current committed form | Code |
|---|---|---|
| MCP `create_process` (per `get_dataset` docs) | **root `url`** | `backend/routers/datasets.py:186` |
| `ProcessEditor` drag-and-drop | **root `url`** (`dict.url`) | `frontend/src/widgets/ProcessEditor.jsx:274` |
| `DatasetSelector` manual pick | `info.json` (`info_url \|\| url`) — already correct | `frontend/src/jsoneditor/DatasetSelector.jsx:34` |

## The key observation

`run()` — old or new, fan-out or not — **always wants a `.msgpack` data file**, never an
`info.json`:

- non-fan-out / `never` / old env → `root.msgpack` (opened whole)
- fan-out fragment → that part's `.msgpack` (today's `_narrow_params`,
  `process.py:67-87`, substitutes `manifest["parts"][slug]["files"][mime_type]`)

The `info.json` manifest is a **coordinator-layer artifact**; it only reaches `run()` by
accident, in the non-fan-out path that passes parameters verbatim
(`process.py:1608-1615`). So the two forms are not "two kinds of input to `run()`" — they
are a coordinator concern that leaked into the stored parameter.

## Design

**One canonical committed form, one backend resolution step.**

1. **Frontend and MCP always commit the `info.json` manifest URL.** Every dataset has an
   `info_url` (rooted *and* rootless — a rootless edit dataset has a null root `url` but
   always an `info_url`, `backend/models/dataset.py:83-91`), so this is the one form that
   can represent every dataset. No entry point ever has to choose.

2. **The backend resolves a dataset param to a `.msgpack` at launch**, symmetrically:
   - **non-fan-out** run (old env, `x-fragmentable: never`/absent, `optional`-off):
     `info.json` → `manifest["files"][mime_type]` = `root.msgpack`.
   - **fan-out** run: `info.json` → `manifest["parts"][slug]["files"][mime_type]` =
     part `.msgpack` (unchanged — this is today's `_narrow_params`).

   `run()`'s contract is unchanged: it always receives a `.msgpack`. **Old-environment
   runners never see `info.json`** — the coordinator rewrites it to `root.msgpack` for
   them.

3. **The resolution is form-agnostic (robustness + legacy coverage).** The backend keys
   not on "ends in `info.json`" but on "is a `/datasets/{id}/` URL", and derives the
   manifest URL from whatever it's given (for an `info.json` value: itself; for a
   `root.msgpack`/part value: the sibling `…/datasets/{id}/info.json`, via the existing
   split-on-`/datasets/{id}/` logic in `Dataset._derive_info_url`,
   `dataset.py:94-117`). This means:
   - **New writes** (info.json) resolve as above.
   - **Already-stored legacy params** (`root.msgpack`, from processes created before this
     change — including the one in the bug) are lifted to their sibling manifest in a
     fan-out run, so they fan out **correctly** instead of corrupting. This is the single
     mechanism that actually closes the bug for existing data, not just new writes.

   Optimisation: a value that is **already a data-file dataset URL** and the run is
   **non-fan-out** needs no manifest read — pass it through verbatim. So legacy
   root-file params incur **zero** new storage reads in the common whole-dataset path;
   only an `info.json` value (or a fan-out run) triggers a manifest read.

4. **Fail loudly, never silently, on the two unresolvable cases:**
   - A **rootless dataset** (`manifest["files"]` has no entry for `mime_type`, i.e. no
     root) resolved for a **non-fan-out** run → raise. You genuinely cannot hand a
     rootless dataset whole to a non-fragmenting `run()`; today this would reach `run()`
     as an un-openable reference and fail obscurely downstream.
   - A dataset param whose referenced dataset / manifest cannot be read → raise, rather
     than passing an unresolved value through.

   (This is the bug doc's "option 3" guard, earned naturally at the resolve step.
   Missed reuse is always safe; a *wrong* result produced silently is not — so the loud
   failure is worth having regardless.)

### Why this is better than the alternatives

- It **removes the choice** instead of trying to coordinate it across every caller
  (the bug doc's "option 1" relies on every caller behaving forever).
- The frontend-snag that killed "always commit the root `.msgpack`" (rootless datasets
  have no root file, and the `DatasetSelector` dict has no such URL to offer) does not
  arise: `info_url` always exists.
- Back-compat is automatic and local to one backend step — old runners are unaffected,
  old stored params keep working (passthrough + fan-out lift).

## Changes

### Backend (`backend/models/process.py`)

- Generalise the manifest predicate/collector from "is `info.json`" to "is a
  `/datasets/{id}/` dataset URL", and derive the manifest URL from any such value
  (reuse the `_derive_info_url` split logic — factor it to a shared helper). Keep a
  single deduped manifest-read pass.
- `_narrow_params` (slug given) stays as-is semantically (part `.msgpack`), but sources
  the manifest via the derived URL so a legacy `root.msgpack` param also narrows.
- **New:** resolve the **non-fan-out** launch payload. The degenerate branch at
  `process.py:1608-1615` currently sends `process_version.parameters` verbatim; it must
  instead send parameters with each dataset param resolved to its `root.msgpack`
  (`manifest["files"][mime_type]`), with the passthrough optimisation (§3) and the
  loud-failure guards (§4). Observe the same transaction discipline as `_fanout_fragments`
  (commit before synchronous fs reads, `process.py:1906-1908`).
- Stored `ProcessVersion.parameters` stay canonical `info.json`; only the **launch
  payload** (`batch_specs`) is resolved — exactly as the fan-out path already only
  resolves into `launch_lists`, never mutating stored params.

### Frontend

- `ProcessEditor.jsx:274` — commit `dict.info_url || dict.url` (prefer the manifest;
  handles rootless where `dict.url` is null). Update the stale comment claiming `dict.url`
  matches a `DatasetSelector` pick (it does not).
- `DatasetSelector.jsx:34` — already commits `info_url || url`. No change (confirm only).

### MCP / docs

- `backend/routers/datasets.py:186` — change the `get_dataset` guidance from "Use the
  'url' field as `input_data`" to **"Use the `info_url` field as `input_data`"**.

### Secondary (related, from the bug doc "option 4")

- `editedVersionRequest` (`frontend/src/datamodel/inUseDiffs.js:260-272`) drops
  `fragmentable` to null on an edited version. Carry the prior version's `fragmentable`
  forward instead, so an edited version preserves its fan-out mode. Not the cause of the
  corruption (the type default re-derives a compatible value), but a correctness/robustness
  gap worth fixing in the same change.

## Non-goals / invariants preserved

- **No on-disk format change, no diff-math change.** Only *which URL form* is stored in a
  parameter and *how the coordinator resolves it* change.
- **Link-don't-copy (CLAUDE.md invariant)** is unaffected: resolution reads manifests and
  reuses existing part URLs; it never mints new URLs for unchanged parts.
- **`extract_dependencies`** already accepts any `/datasets/{id}/` file as a dependency
  (`process.py:257-304`), so wiring works for `info.json` unchanged.

## Test / verification scenarios

1. **Bug reproduction** (existing process, legacy `root.msgpack` `input_data`, edit one
   line → v2): v2 now fans out over the **union** of the 30 survey lines and the diff's
   one line; the diff narrows per part (passthrough/empty for 29, applied for the edited
   line); output is a correct 30-part rooted dataset. No corruption.
2. **New process via MCP** using `info_url`: v1 fans out correctly; edit → v2 correct.
3. **Old environment** (no `x-fragmentable`), `info.json` param: non-fan-out branch
   resolves to `root.msgpack`; runner opens it unchanged.
4. **`x-fragmentable: never`** env, `info.json` param: same — resolved to root, whole run.
5. **Legacy process, old env, stored `root.msgpack`**: passthrough; zero new storage
   reads; identical behaviour to today.
6. **Rootless dataset into a non-fan-out run**: raises loudly (not silent breakage).
7. **Rootless edit dataset into a fan-out run** (the normal plan-09 path): narrows per
   part as today.

## Open questions

- Shape of the loud failure in (6): a 4xx at create time (preferred — fail before launch)
  vs a job-launch error. Create-time needs the manifest read during validation.
- Whether to add a lightweight one-off backfill that rewrites existing processes'
  `root.msgpack` dataset params to `info.json` for canonical cleanliness, or rely solely
  on the backend form-agnostic resolution (§3) to keep them correct in place. The latter
  is sufficient for correctness; the former is cosmetic.
