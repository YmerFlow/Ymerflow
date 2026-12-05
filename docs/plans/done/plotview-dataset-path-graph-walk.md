# Walk the process graph in dataset/process-version path references

**State:** decided 2026-12-04, ready to implement
**Labels:** enhancement, frontend, backend, plotview
**Related:** `docs/plans/pipeline-edit-points.md`, `docs/plans/cross-dataset-current-sounding.md`

## Context

Plot layer types reference datasets and process versions through a special
combobox (`frontend/src/jsoneditor/DatasetColumnCombobox.jsx`, driven by the
`processVersion` / `datasetPath` / `expression` schema `x-format` markers).
Today those references are **flat and positional**:

- process version — `current` or `<procName>.<version>` (2 segments)
- dataset — `current.<ds>` or `<procName>.<version>.<ds>` (3 segments)
- column — the dataset form plus a trailing `.<col>` (4 segments)

This lets a layer name only the active process's data or one explicitly-named
process version's output. There is no way to say "the dataset that was fed
*into* this process as input X", nor to hop further back along the chain that
produced the current result.

We want to extend these references so they can **walk the process dependency
graph** — the exact graph the Flow view / process-overview widget draws. Because
a dataset can only be plotted when its process version ran to completion
(`state === 'done'`), and such a version's inputs are themselves outputs of
already-completed versions, walking that graph is always well-defined.

### New grammar

A reference is a **process path** followed by a terminal dataset (and, for
columns, a trailing column). A process path resolves to a process version:

- base: `current` (the active version) or `<procName>.<version>`
- inductive step: `<process path>.<inputName>` resolves to the process version
  that **produced** the dataset used as input `inputName` of the version the
  prefix resolves to.

So:

| reference | resolves to |
|---|---|
| `current.out` | output dataset `out` of the current version (today's behavior) |
| `current.in` | input dataset `in` of the current version (= its upstream source dataset) |
| `current.in.out` | output `out` of the version that produced the current version's input `in` |
| `current.in.in2.out` | two hops upstream, then output `out` |
| `<proc>.<ver>.in.out` | same, from an explicitly-named base version |

An **input name** is matched against `encodeSeg(dep.target_param_name)` for each
entry of `versionObj.dependencies` — identical to the labels the Flow view puts
on a node's input handles (`frontend/src/widgets/FlowView/ProcessNode.jsx:65-74`),
e.g. `data` or `steps[0].input` (which encodes to the single segment
`steps[0],input`). An **output name** is matched against `encodeSeg(k)` over
`Object.keys(versionObj.outputs)` (today's rule, unchanged).

## What exists

**The graph is already resolved for us.** Each process version carries
`versionObj.dependencies` — a backend-computed array whose entries are
`{ source_process_id, source_process_version, source_dataset_name, target_param_name }`
(`backend/models/process.py` `extract_dependencies` + `backend/models/dataset.py`
`resolve_dependencies`, stored on `ProcessVersion.dependencies`, served verbose
via `GET /projects/{id}/processes?verbose=true`). This is exactly the adjacency
the Flow view consumes in `ProcessGraphView.jsx:168-195`. One `dependencies`
entry = one input: `target_param_name` names it, and
`(source_process_id, source_process_version)` is the producing version, with
`source_dataset_name` the upstream output it came from. We do **not** re-parse
parameters or process-type schemas to walk — we follow `dependencies`.

**Current resolvers, all hard-coded to fixed segment counts:**

- `frontend/src/datamodel/processRef.js` `resolveProcessRef` — 2-segment base only.
- `frontend/src/datamodel/inUseDiffs.js:14` `resolveEditTarget` — 3-segment dataset path.
- `frontend/src/widgets/PlotView/pinnedDatasets.js` — `pinnedDatasetPaths`
  (`segs.length < 3 || segs[0] === 'current'` skip + `slice(0,3)`),
  `pinnedDatasetId` (`[proc, ver, ds]` destructure), `loadPinnedData`,
  `addPinnedData` (`[procName, ver, dsName, partSeg]` destructure, nests data at
  exactly 3 levels).
- `frontend/src/widgets/PlotView/colorUtils.js:50` `resolveDataPath` —
  `path.split('.').reduce((o,k)=>o?.[k], obj)`. **Already walks arbitrary depth**;
  needs no change as long as pinned data is nested at the full encoded path.
- `frontend/src/jsoneditor/DatasetColumnCombobox.jsx` `buildOptions` (flat
  enumeration), `triggerLazyLoad` (3-segment destructure for column loading),
  drop handler.

**Segment encoding (load-bearing invariant):** name segments are encoded with
`encodeSeg` (`.`→`,`, `frontend/src/datamodel/datasetPath.js:19`) and compared in
encoded space; version numbers and the trailing column keep real dots. Multi-part
`target_param_name`s like `steps[0].input` become one encoded segment
`steps[0],input`, so positional `split('.')` stays correct. The backend mirror is
`_encode_seg` (`backend/routers/workspaces.py:481`) — the two must stay identical.

**Backend completion** (MCP tools only — the live combobox builds options
client-side and does not call these): `complete_process_version_path`,
`complete_dataset_path`, `complete_column_path` in `backend/routers/workspaces.py`
(~630/662/697) with helpers `_load_project_processes` (466),
`_current_datasets`/`_current_dataset_names` (525/545), `_resolve_example_version`
(504), `_dataset_columns` (578). `_load_project_processes` eager-loads
`versions` + `datasets`; `dependencies` is a JSON column already loaded with each
version.

## Design

### Resolution rules (the single source of truth)

Resolving an encoded segment list against a starting version proceeds segment by
segment. At each step, with the "current version" PV and segment `seg`:

1. **Base** — first consume the base: `segments[0] === 'current'` → the active
   version (1 segment); else `<procName>.<version>` (2 segments).
2. **Each subsequent segment `seg`** is matched against the current version PV,
   always **preferring a graph step over a part/column** (the greedy rule —
   "dataset names override part names"):
   - `seg` matches an **output** key of PV → that output is a **terminal**
     dataset; walking stops and any remaining segments are its part/column tail
     (as today — outputs are never descended through).
   - `seg` matches an **input** of PV (`dep.target_param_name`):
     - **last segment** → terminal **input** dataset, which *is* the upstream
       source dataset: resolve to `(source_process_id, source_process_version)`
       with output `source_dataset_name`.
     - **followed by `next`** → look one segment ahead at the producing upstream
       version PV_up. If `next` matches an output or input of PV_up, **descend**
       (PV becomes PV_up and resolution continues). Otherwise **fall back**:
       `seg` is the terminal input dataset and `next…` is *its* part/column tail.
   - `seg` matches neither output nor input of PV → unresolvable (`null`).
3. Every version entered during the walk must have `state === 'done'`; otherwise
   `null` (we never resolve a path through an incomplete version).

**Collision rule (deterministic).** A segment naming both an output and an input
of PV resolves as the **output** (preserves today's `<ds>.<part>` meaning; the
output namespace wins). The greedy rule plus the one-segment lookahead make the
only remaining ambiguity fully determined: `<path>.<in>.<X>` means "output/input
`X` of `<in>`'s producer" when such a child exists, and "part/column `X` of the
input dataset `<path>.<in>`" otherwise. So an explicit fixed part/column of an
*input* terminal **is** expressible — except in the rare case where `X` also
names an output/input of the producer, where the graph step wins.

### Frontend

**1. New shared resolver — `frontend/src/datamodel/processRef.js`.**
Add, alongside `resolveProcessRef` (keep it as the base-only helper it is):

- `resolveProcessPath(value, activeProcess, processes)` → `{ process, versionObj }`
  or `null`. Implements base + input-descend steps (rules 1–3, inputs only; an
  output or last-segment input is *not* a process path). Used by
  `processVersion` references and as the engine for dataset resolution. Build an
  `id → process` map once; find the producing version by
  `process.versions.find(v => v.version === dep.source_process_version)`.
- `resolveDatasetPath(value, activeProcess, processes)` →
  `{ process, versionObj, datasetName, datasetId, consumed }` or `null`. Applies
  the greedy terminal + one-segment-lookahead fallback (rules above); `consumed`
  is the number of leading segments that form the process-path + terminal
  dataset, so callers know where the part/column tail begins. `datasetId` is the
  last URL segment of `versionObj.outputs[datasetName]`.
- `relativeDatasetPathFromCurrent(activeProcess, processes, targetProcessId,
  targetVersion, encodedOutputName)` → a `current.<in>…<out>` string or `null`.
  The **inverse** of `resolveDatasetPath`: a BFS from the active version over the
  same `dependencies` edges, in reverse (each dep of version V is an edge
  `V --encodeSeg(dep.target_param_name)--> producer(dep.source_process_id,
  dep.source_process_version)`). On reaching `(targetProcessId, targetVersion)`,
  return `'current.' + segs.join('.') + '.' + encodedOutputName` for the
  shortest path (segs is the ordered list of `target_param_name` segments walked;
  the zero-hop case is today's `current.<ds>`). Only traverse `state === 'done'`
  versions. Returns `null` when the target is unreachable. Used by the drag-drop
  pin logic (§5).

Reuse `encodeSeg`; compare every name in encoded space.

**2. `resolveEditTarget` (`inUseDiffs.js`)** — reimplement on top of
`resolveDatasetPath` (variable length) instead of the hard-coded 3-segment
parse. Behavior for existing 3-segment paths is unchanged.

**3. PlotView pinned loading (`pinnedDatasets.js`)** — generalize from fixed 3
segments to the resolver:
- `pinnedDatasetPaths(layers)` — for each string param value, resolve it with
  `resolveDatasetPath`. **Pin it unless** it resolves to the *active* version's
  own output addressed directly as `current.<ds>` (that data is already loaded
  by the active-version fetch). This replaces the blunt `segs[0] === 'current'`
  skip, so `current.in.out`-style walks under the current version *are* pinned.
  Group by the consumed dataset-path prefix; collect the trailing tail segment
  (`segs[consumed] ?? null`) exactly as the old 4th segment.
- `pinnedDatasetId(dsPath, …)` — replace the `[proc, ver, ds]` destructure with
  `resolveDatasetPath(dsPath).datasetId`.
- `addPinnedData` — nest `rawData` and the `_children` `DataGroup` chain at the
  **full** encoded consumed path (loop over its segments) rather than the fixed
  `dataForPlot[procName][ver][dsName]`. `resolveDataPath` then reads it
  unchanged. The part-vs-column tail handling (`PinnedGroup`, followed part) is
  unchanged; only the depth of the address changes.

**4. Combobox (`DatasetColumnCombobox.jsx`) — two-hop contextual options.**
Replace the flat `buildOptions` enumeration with an anchor-relative, two-hop
generator (this subsumes today's list when nothing is typed):
- The **anchor** = the longest committed prefix (up to the last `.`) that
  `resolveProcessPath` resolves to a version; the text after the last `.` filters
  the final segment. At the top level the anchor candidates are the base process
  paths (`current`, every `<proc>.<ver>`).
- **Hop 1** — the anchor version's **outputs** (terminal) and **inputs**
  (terminal-as-input, and descendable). Rendered as full encoded paths
  `anchor.<name>`.
- **Hop 2** — for each descendable input child (step to its upstream version),
  that version's outputs and inputs, rendered as `anchor.<input>.<name>`. The
  part/column fallback tail of an input terminal (names that are *not* a child of
  the producer) is surfaced through the same lazy-load + stub-row path as column
  completion, so it needn't be enumerated eagerly.
- **Per mode:** `process` offers inputs as the descendable continuations and
  does *not* offer outputs as hop-2 (an output is not a process path); `dataset`
  offers both outputs and inputs; `column` keeps its lazily-loaded column tail as
  the deeper hop (reuse `triggerLazyLoad`, now resolving the variable-length
  dataset prefix via `resolveDatasetPath`, and the existing greyed stub-row
  pattern for not-yet-loaded columns).
- `targetMediatypes` filtering (`datasetPathAllowed`) still applies to terminal
  dataset options.
- Update `triggerLazyLoad` and the drag-drop handler to use `resolveDatasetPath`
  instead of the 3-segment destructure (drop-handler pin logic covered in §5).

**5. Drag-drop: relative-pin any dataset reachable from current.**
Today a dropped dataset's reference is a binary choice between the pinned
absolute path (`<proc>.<ver>.<ds>`) and `current.<ds>` — and the unpinned
`current.<ds>` option only exists when the dropped dataset *is* the active
version (`PlotView/index.jsx:218-240`, `DatasetColumnCombobox.jsx:52-60`, menu
in `dnd/DatasetDropMenu.jsx`). Generalize the "follow current" option to **any
dataset reachable from the active version along the input graph**, using
`relativeDatasetPathFromCurrent` to compute the relative `current.<in>…<out>`
string (the drag payload already carries `processId`, `processVersion`, and the
encoded dataset name as `datasetPath.split('.')[2]` — `dnd/datasetDnd.js:11`,
`FlowView/ProcessNode.jsx:154`).

- In **both** drop handlers, replace the `isCurrent` / `currentPath` pair with
  `const relPath = relativeDatasetPathFromCurrent(activeProcess, processes,
  item.processId, item.processVersion, item.datasetPath.split('.')[2])`. A
  reachable dataset (`relPath != null`) is treated **exactly like the current
  process is today**: the menu opens with the thumbtack **defaulting to unpinned
  (relative)**, toggleable to the absolute pin. `currentPath` becomes `relPath`
  (the zero-hop case is unchanged `current.<ds>`). Only genuinely *unreachable*
  datasets keep the pinned-absolute, locked-thumbtack behavior.
- **PlotView auto-drop:** the single-compatible-candidate fast path
  (`index.jsx:224`, currently `cands.length === 1 && !isCurrent` → append pinned,
  no menu) now also skips when `relPath != null` — i.e. reachable datasets always
  open the menu (consistent with how the current process never auto-drops), and
  only unreachable single-candidate drops auto-pin silently.
- `DatasetDropMenu` is reused unchanged except its initial pin state: it
  currently derives `useState(!pinnable)` from the `pinnable` prop, conflating
  "can toggle" with "starts unpinned". Split them — `pinnable` stays "toggle
  enabled" (now = `relPath != null`), and the initial pinned state comes from a
  new explicit prop (reachable → start unpinned). No visual change.
- No backend changes and no new server calls — this is pure in-memory graph walk
  over already-loaded `processes`, same as the resolver.

### Backend (MCP parity — `backend/routers/workspaces.py`)

Mirror the resolution rules so the three `complete_*` tools walk the graph too.

- Add Python helpers next to the existing ones: a map from
  `(process_id, version)` to the loaded `ProcessVersion`, an input enumerator
  reading `pv.dependencies` (each `target_param_name`, encoded with
  `_encode_seg`), and `_resolve_process_path(prefix_segments, …)` that implements
  base + input-descend (done-only), returning the resolved version — the exact
  analogue of `resolveProcessPath`.
- `complete_process_version_path` — in addition to `current` / `<proc>.<ver>`,
  offer the two-hop input continuations from the resolved prefix.
- `complete_dataset_path` — from the resolved prefix version, offer its outputs
  and inputs (two hops), not just the flat per-version output list.
- `complete_column_path` — resolve the (now variable-length) dataset prefix via
  the new helper, then read columns with `_dataset_columns` as today.
- "current" on the backend still needs a concrete anchor: walking from `current`
  requires `example_process_id` (+ `version`) as it does now; without it, only
  explicit `<proc>.<ver>` bases can be walked. Keep the existing union behavior
  for the bare non-walk `current.<ds>` case.
- Keep `_encode_seg` byte-for-byte identical to the frontend `encodeSeg`.

## Implementation Steps

1. **`processRef.js`** — add `resolveProcessPath`, `resolveDatasetPath`, and
   `relativeDatasetPathFromCurrent` (the resolution engine + its inverse).
   Unit-test the base, single-output, input-terminal, and multi-hop cases.
2. **`inUseDiffs.js`** — reimplement `resolveEditTarget` on `resolveDatasetPath`.
3. **`pinnedDatasets.js`** — generalize `pinnedDatasetPaths`, `pinnedDatasetId`,
   `addPinnedData` to variable-length paths and the new current-vs-pinned rule.
4. **`DatasetColumnCombobox.jsx`** — two-hop contextual `buildOptions`;
   update `triggerLazyLoad` and the drop handler.
5. **Drag-drop relative pin (§5)** — `DatasetDropMenu.jsx` (split initial-pinned
   from `pinnable`) + both drop handlers (`PlotView/index.jsx`,
   `DatasetColumnCombobox.jsx`) switched to `relativeDatasetPathFromCurrent`,
   including the PlotView auto-drop guard.
6. **`backend/routers/workspaces.py`** — add the walk helpers and extend the
   three `complete_*` endpoints.
7. Docs touch-up: note the walk grammar where the path format is described
   (`pinnedDatasets.js` header comment and any user/forms docs that show the
   `current.<ds>` / `<proc>.<ver>.<ds>` forms).

## Verification

- **Resolver unit tests** (frontend Jest): feed synthetic `processes` with
  `dependencies`/`outputs` and assert `resolveProcessPath` / `resolveDatasetPath`
  on each grammar row in the table above, plus: unresolvable segment → `null`,
  path through a non-`done` version → `null`, output-vs-input name collision →
  output wins, and the lookahead fallback — `…​.in.X` with `X` a part of `in`'s
  dataset resolves to the input terminal + part tail, while `…​.in.out` (with
  `out` a producer output) descends instead.
- **End-to-end in the running app** using an existing project that has a chain
  of completed processes (e.g. import → inversion). In a plot layer's dataset
  field, confirm the two-hop suggestions appear, type `current.<input>.<output>`,
  and confirm the panel loads the upstream dataset (not empty, correct part
  following the selected line). Confirm existing `current.<ds>` and
  `<proc>.<ver>.<ds>` layers still render identically (no regression).
- **Drag-drop relative pin** — drag an *upstream* dataset (one reachable from the
  active version via inputs, but belonging to a different process) onto a
  PlotView and onto a layer's dataset field. Confirm the menu opens with the
  thumbtack unpinned by default, that accepting writes a `current.<in>…<out>`
  path, and that clicking the thumbtack switches to the absolute
  `<proc>.<ver>.<ds>`. Confirm dragging the active version's own dataset behaves
  exactly as before, and that an *unreachable* dataset still auto-pins (single
  candidate) / opens with a locked thumbtack.
- **Backend/MCP** via the YmerFlow MCP server (per CLAUDE.md rule 11, not curl):
  call `complete_process_version_path`, `complete_dataset_path`, and
  `complete_column_path` with `example_process_id`/`version` set to a completed
  version and a `prefix` that walks one input hop; assert the returned
  completions include the upstream version's outputs/inputs. Confirm the
  frontend `encodeSeg` and backend `_encode_seg` produce identical segments for a
  `steps[0].input`-style input name.

## Not in this plan

- No change to how `dependencies` is computed or stored (already present and
  backend-resolved).
- No new graph-walk UI in the Flow view itself — this is purely the reference
  grammar used by plot layers (and the MCP completion tools).
- `resolveDataPath` (`colorUtils.js`) is intentionally untouched — it already
  walks arbitrary depth once data is nested at the full path.
