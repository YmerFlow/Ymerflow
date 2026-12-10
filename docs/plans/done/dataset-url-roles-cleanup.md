# Dataset URL roles — cleanup

## Status

Plan. **Not yet implemented.** Cleans up the scattered "old format / new format"
dataset-URL parsing that caused the `pre_averaging` manual-edit save failure
(`datasetIdFromUrl` in `inUseDiffs.js` handled only the storage-file shape, but the
`outputs` map it was fed always carries the reference shape). A one-line fix already
landed on `inUseDiffs.datasetIdFromUrl` (now handles both); this plan removes the
underlying smell so the bug class can't recur.

## The core finding

There are two dataset-URL shapes in the system. They are **not** an old/new temporal
migration — they are two **roles**, each with exactly one producer and one meaning,
coexisting permanently:

| Role | Shape | Sole producer | Where it appears | Resolved by |
|------|-------|---------------|------------------|-------------|
| **Reference** (role A) | `{base}/projects/{pid}/dataset/{id}` | `ProcessVersion.build_outputs` (`backend/models/process.py:526`) | **only** the `outputs` map | `GET /projects/{pid}/dataset/{id}` → a dataset *row* |
| **File** (role B) | `{base}/files/{bucket}/…/datasets/{id}/…` | `storage_url_to_http_url` (`backend/services/storage_service.py`) | dataset `parts`, dataset `url`/`info_url`, **current** param values | the `/files/` passthrough → a *file* |

Git confirms the roles are stable, not transitional:
- `build_outputs` has emitted a reference URL since `e4ca481` ("Finally got the new url
  structure to work"); `68ccf80` ("Readonly project links") only scoped it under
  `/projects/{pid}/`. It has **never** emitted a `/files/.../datasets/` URL.
- `137e8c3` ("Refactor storage urls") changed role B's file shape and, in the same
  commit, sprinkled `// supports both old and new formats` + an `includes('/datasets/')`
  branch into every site it touched. That comment — framing two orthogonal roles as a
  version migration — is the actual defect. It propagated by copy-paste.

**Consequence:** every site that reads the `outputs` map only ever sees role A, so its
role-B branch is dead code; every site that reads a param/file ref sees role B (today).
The one real exception is **temporal**: params persisted *before* `137e8c3`/`68ccf80`
may still hold a role-A reference URL (see decision 1).

## Call-site inventory

### Reads the `outputs` map → role A only (role-B branch is dead)
- `frontend/src/datamodel/api.js:getProcessOutputs` (427-439)
- `frontend/src/ProcessSelector.jsx` (72-79) — iterates `versionData.outputs`
- `frontend/src/datamodel/inUseDiffs.js:datasetIdFromUrl` (405) + its two callers (462, 532)
- `frontend/src/datamodel/processRef.js:datasetResult` (120) — already role-A-only (correct)
- `frontend/src/widgets/FlowView/ProcessInfoPopover.jsx` (82) — already role-A-only (correct)
- `frontend/src/widgets/FlowView/ProcessNode.jsx` (151) — already role-A-only (correct)
- `frontend/src/jsoneditor/DatasetColumnCombobox.jsx` (140) — already role-A-only (correct)
- `frontend/src/widgets/Export.jsx` (74) — already role-A-only (correct)

### Reads a param / selector value → role B today (role-A branch is legacy or dead)
- `frontend/src/jsoneditor/DatasetSelector.jsx` (48-76) — `value` is a persisted param.
  Writes (`onChange`) are **always** role B (`ds.info_url || ds.url`, `item.url`). The
  role-A branch (64) fires only for a **pre-refactor persisted** value → genuinely
  temporal (decision 1).
- `frontend/src/widgets/AEMModelSimulator/LoadModelDialog.jsx` (26-46) — `value` is
  **transient** `DatasetSelector` state, never persisted. Its role-A branch is **dead
  code** → reduce to role B unconditionally.

### Backend — reads params → both (legacy, decision 1)
- `backend/models/process.py:extract_dependencies` (257-290) — params can be role A
  (legacy) or role B (current). Same temporal question as DatasetSelector.

## Plan

### 1. Name the roles (shared, single-responsibility helpers)

Replace the scattered inline parsing with two clearly-named, role-documented helpers —
**not** one "handles both" helper (that would re-enshrine the smell). Frontend, in
`frontend/src/datamodel/datasetUrl.js` (new, co-located with `api.js`):

```js
// A dataset REFERENCE URL — {base}/projects/{pid}/dataset/{id}. The form used ONLY in a
// process version's `outputs` map (backend build_outputs). Points at a dataset ROW. This
// is a role, not a legacy format: it coexists permanently with the file URL below.
export function datasetIdFromRefUrl(url) {
  return url ? (url.split('/').pop() || null) : null;
}

// A dataset FILE URL — {base}/files/{bucket}/…/datasets/{id}/… . The form used in dataset
// parts, a dataset's url/info_url, and (current) param values. Points at a FILE.
export function datasetIdFromFileUrl(url) {
  const m = url && url.match(/\/datasets\/([^/]+)\//);
  return m ? m[1] : null;
}
```

Every outputs-map site calls `datasetIdFromRefUrl`; every file/param site calls
`datasetIdFromFileUrl`. No site branches on `includes('/datasets/')` anymore — the choice
is made once, by which helper the site imports, matching what that site provably receives.

### 2. Convert the outputs-map consumers to `datasetIdFromRefUrl`
- `api.js:getProcessOutputs` — drop the `if/else`; call `datasetIdFromRefUrl`.
- `ProcessSelector.jsx` — drop the ternary; call `datasetIdFromRefUrl`.
- `inUseDiffs.js:datasetIdFromUrl` — **delete it** (revert the stopgap) and have its two
  callers use `datasetIdFromRefUrl`. (`editedVer.outputs[...]` is always role A.)
- The four already-correct `split('/').pop()` sites (`processRef`, `ProcessInfoPopover`,
  `ProcessNode`, `DatasetColumnCombobox`, `Export`) — swap the raw `.pop()` for
  `datasetIdFromRefUrl` so the role is named at the call site (behaviour identical).

### 3. Convert the file/param consumers to `datasetIdFromFileUrl`
- `LoadModelDialog.jsx` — `value` is **transient** `DatasetSelector` state, never a
  persisted param, so its role-A fallback is dead code. Drop it; call
  `datasetIdFromFileUrl` only.
- `DatasetSelector.jsx` — **keep dual support** (decided). `value` is a persisted param,
  so the role-A branch is genuine backwards-compat for params written before `137e8c3`
  (then a dataset committed `{base}/dataset/{id}`). Keep both branches but add a comment:
  the `/datasets/` (file-URL) branch is the current form; the `/dataset/{id}`
  (reference-URL) branch is **backwards-compatibility for params persisted before the
  `137e8c3` storage-URL refactor** — not a role distinction. Route each branch through the
  named helper (`datasetIdFromFileUrl` / `datasetIdFromRefUrl`) so the two shapes are
  named, not inline-regex'd.

### 4. Fix the comments at the source
- `backend/models/process.py:265-266`, `backend/services/storage_service.py` docstrings,
  and any remaining `// old format / new format` comments: relabel as **reference URL
  (outputs) vs file URL (parts/params)**, role-based, not temporal. State the invariant:
  *the outputs map is always a reference URL; it is never a file URL.*

## Decisions (resolved)

### The one genuinely-dual case: legacy persisted params — **keep a labelled dual, no migration**

A dataset param persisted before `137e8c3` holds the old reference URL
`{base}/dataset/{id}` (a dataset then committed `ds.url` in that shape); params written
after hold the new file URL. This is the **only** true old/new split in the system, and
it lives in exactly the persisted-param consumers:

- **`DatasetSelector.jsx`** — keep dual support, add the backwards-compat comment
  (step 3). No data migration; old projects keep loading.
- **`extract_dependencies`** (backend) — the temporal twin, reading the same persisted
  params. Gets the matching backwards-compat comment **if** backend scope is included
  (see open decision).

Everywhere else the dual handling was **role-based and dead code**, so it is removed, not
kept:
- **`ProcessSelector.jsx`** — reads the `outputs` map (always a reference URL), so its
  file-URL branch is never hit. **Reduced to reference-URL-only** (`datasetIdFromRefUrl`).
- **`LoadModelDialog.jsx`** — transient selector state, never persisted → file-URL-only.
- All other outputs-map consumers → `datasetIdFromRefUrl` (step 2).

## Open decision

### Scope: frontend-only or include backend?

Steps 1-3 are frontend. Step 4 (comment relabel) + the `extract_dependencies`
backwards-compat comment touch `process.py` / `storage_service.py`. Confirm whether this
cleanup includes the backend comment work or stays frontend-only (backend as a follow-up).

## Out of scope / non-goals
- No change to either URL shape on the wire — both roles stay exactly as produced today.
- No change to `build_outputs` (reference URL is correct for the outputs map).
- Not touching the `/files/` passthrough, storage translation, or dependency-graph logic
  beyond the parsing helpers and comments.

## Test / verification
- Re-run the `pre_averaging` manual-edit save end-to-end (the original repro) — succeeds.
- Edit + save `processed_data` (same role-A outputs URL) — succeeds (previously would
  have failed identically).
- `inUseDiffs.test.js` — update to the renamed helper; keep the line-less-survey cases.
- Grep gate: no `includes('/datasets/')` branching left in outputs-map consumers; no
  `// old format / new format` comments remain.
