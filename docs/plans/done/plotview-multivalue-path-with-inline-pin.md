# Multi-value path references with an inline pin toggle

**State:** draft 2026-12-05, pending discussion/commit
**Labels:** enhancement, frontend, plotview, forms
**Related / builds on:** `docs/plans/done/plotview-dataset-path-graph-walk.md`
(the graph-walk grammar and resolvers this plan extends),
`docs/plans/done/publication-readonly-projects.md` (unrelated, for endpoint shape only)

## Context

Today a plot layer references a dataset / process-version / column through a
single string path, edited in `DatasetColumnCombobox`
(`frontend/src/jsoneditor/DatasetColumnCombobox.jsx`, driven by the
`processVersion` / `datasetPath` / `expression` schema `x-format` markers, wired
via `ProcessVersionField.jsx` / `DatasetPathField.jsx` / `ExpressionField.jsx`).
A path either walks the process graph relatively (`current.<in>…<out>`) or names
a version absolutely (`<proc>.<ver>.<ds>`) — the "pinned" vs "relative"
distinction that today only surfaces at **drop time** via the `DatasetDropMenu`
thumbtack (`frontend/src/dnd/DatasetDropMenu.jsx`).

Two gaps:

1. **A reference holds exactly one path.** When a workspace is reused across
   different current processes, a single relative path may not resolve for every
   one of them (that input/output simply isn't in this process's graph), and the
   layer silently shows nothing. There is no way to say "use A, but fall back to
   B if A doesn't resolve here".

2. **Pin/unpin is only reachable while dropping.** Once a path is committed there
   is no inline control to flip an entry between its pinned-absolute and
   relative-`current.*` forms; you must delete and re-drop.

This plan makes a reference field hold an **ordered list of alternatives** tried
in order (first that resolves against the current process wins), and gives every
committed entry an inline **pin toggle** that converts it between its
absolute (pinned) and relative (unpinned) forms using the existing forward /
reverse resolvers.

## Decisions (settled)

- **Storage:** string-or-array **union**. A field value is a plain string
  (legacy, single) **or** an array of strings (ordered alternatives). No schema
  change, no migration; a single-alternative field persists as the bare string
  it is today (byte-for-byte identical JSON).
- **No-match behavior:** when **none** of a field's alternatives resolve against
  the current process, the field collapses to **nothing** — the param is omitted
  from the config handed to gladly, so the layer draws nothing for it.
- **Scope:** all three combobox modes — `dataset` (`datasetPath`), `process`
  (`processVersion`), and `column`/`expression`. They share
  `DatasetColumnCombobox`, so the list + pin UI is implemented once.
- **UI:** each alternative is its own editable combobox row with a pin toggle and
  an ✕ remove button, plus a trailing empty row to add one; small up/down arrows
  reorder (order = fallback priority). No drag-and-drop dependency.

## What exists (reused unchanged or extended)

- **Forward resolvers** (`frontend/src/datamodel/processRef.js`):
  `resolveProcessPath(value, activeProcess, processes)` → `{process, version,
  versionObj}` | null; `resolveDatasetPath(value, …)` → `{process, version,
  versionObj, datasetName, datasetId, consumed}` | null (`consumed` = leading
  segments forming process-path + terminal dataset; the tail begins there).
- **Reverse resolver (dataset only):** `relativeDatasetPathFromCurrent(
  activeProcess, processes, targetProcessId, targetVersion, encodedOutputName)`
  → `current.<in>…<out>` | null. We add a **process** sibling (below).
- **Segment encoding:** `encodeSeg` (`frontend/src/datamodel/datasetPath.js`),
  compared in encoded space everywhere.
- **Pin UI + drop flow:** `DatasetDropMenu` (thumbtack toggles `pinnedPath` ↔
  `currentPath`); PlotView drop (`index.jsx:204-246`) and combobox drop
  (`DatasetColumnCombobox.jsx:53-60`) already compute both forms via the
  resolvers. We reuse the same path-building logic inline.
- **Config → gladly seam:** layer params flow nearly verbatim into gladly at
  `index.jsx:576` (`plot.update({config})`). gladly built-in layers resolve
  column strings via `_children`; custom layers read `params.dataset` through
  `resolveDataPath` (`colorUtils.js:50`). **A param value must be a single
  resolvable string (or absent) by the time it reaches gladly.**
- **Downstream readers of `params.dataset` as a single string:** the InUse
  selection/click handlers (`index.jsx` via `configRef.current`), the save-point
  edit loader (`index.jsx:287-294`, raw `config.layers`), and pinned loading
  (`index.jsx:281`, raw `config.layers`). All of these must read the
  **collapsed** config, not the raw array.
- **Schema-field detection:** `datasetField(schema)` in
  `widgets/PlotView/datasetDrop.js:11` already finds the one `x-format:
  'datasetPath'` field of a layer schema — the pattern we generalize to find all
  reference fields for schema-guided collapse.

## Design

### 1. Value shape helpers (`processRef.js` or a small `pathList.js`)

- `asList(value)` → `[]` for `''`/null/undefined, `value` if already an array,
  else `[value]`.
- `normalizeOut(list)` → `''` for length 0, `list[0]` for length 1, else `list`.
  Keeps single-alternative fields stored as the bare string they are today.
- `chooseResolved(list, activeProcess, processes)` → the **first** entry `e` for
  which `resolveDatasetPath(e) || resolveProcessPath(e)` is non-null, or
  `undefined` when none resolve. This is the single source of truth for "which
  alternative wins"; both the gladly-collapse and pinned-loading use it so they
  always agree.

### 2. Pin / unpin a single path (`processRef.js`)

- Add `relativeProcessPathFromCurrent(activeProcess, processes, targetProcessId,
  targetVersion)` → `current.<in>…` | null: the exact BFS of
  `relativeDatasetPathFromCurrent` **without** the trailing output segment
  (zero-hop = `'current'`). Used to unpin a `processVersion` entry.
- Add `toPinnedPath(value, activeProcess, processes)` → absolute string | null:
  - process-shaped (`resolveProcessPath` resolves, no terminal dataset) →
    `` `${encodeSeg(process.name)}.${version}` ``;
  - dataset/column-shaped (`resolveDatasetPath` resolves) →
    `` `${encodeSeg(process.name)}.${version}.${encodeSeg(datasetName)}` `` + the
    tail `segs.slice(consumed)` re-joined with `.` (part/column preserved).
  - `null` when the value does not resolve → pin disabled for that entry.
- Add `toRelativePath(value, activeProcess, processes)` → `current.*` string |
  null, the inverse:
  - process-shaped → `relativeProcessPathFromCurrent(…)`;
  - dataset/column-shaped → `relativeDatasetPathFromCurrent(…,
    encodeSeg(datasetName))` + the same tail.
  - `null` when the target version is unreachable from current → unpin disabled
    (locked pinned), mirroring today's non-`pinnable` drop case.
- "Is this entry pinned?" = `!value.startsWith('current')` (the natural
  definition; a `current.*` path is relative, anything else is absolute).

### 3. Schema-guided collapse for gladly (`widgets/PlotView`)

Add `collapseConfigRefs(config, activeProcess, processes)` (new small module,
e.g. `widgets/PlotView/multiValuePaths.js`) that returns a config whose every
**reference-field** param has been collapsed array → single effective string via
`chooseResolved`, **omitting the param entirely when none resolve**. Reference
fields are found per layer from its gladly schema:

- generalize `datasetField` → `referenceFieldNames(schema)` returning every
  property whose `x-format` ∈ `{datasetPath, processVersion, expression}`;
- for each layer `{Type: params}`, resolve `getLayerType(Type).schema(data)`
  (same call `datasetDrop.js` already makes; `data` may be the dataForPlot being
  built, or `{}` — only the static `x-format` markers matter), and collapse only
  those params. **Non-reference array params are left untouched** (this is why
  collapse is schema-guided rather than "any array value").

In `PlotView`, compute `const resolvedConfig = useMemo(() =>
collapseConfigRefs(config, activeProcess, processes), [config, activeProcess,
processes])` and feed it to **every** consumer that reads paths:

- the `sanitizedConfig` build (`index.jsx:514-530`) starts from `resolvedConfig`
  instead of `config`;
- `loadPinnedData(resolvedConfig.layers, …)` (`index.jsx:281`);
- the save-point edit effect (`index.jsx:287-294`) reads
  `resolvedConfig.layers`;
- `configRef.current` therefore already holds collapsed single strings, so the
  InUse selection/click handlers that read `params.dataset` need **no** change.

The editor (rjsf form / combobox) continues to bind the **raw** `config` value
(the array), so the user keeps editing alternatives; only the gladly-facing copy
is collapsed.

### 4. `pinnedDatasets.js` — accept arrays defensively

`pinnedDatasetPaths` scans **all** param values string-by-string today. Because
it is now fed the already-collapsed `resolvedConfig.layers`, every value it sees
is a single string again and it needs **no change**. (If a raw array ever reaches
it, extend the inner loop to `chooseResolved` that value; keep this as a one-line
guard rather than re-deriving the collapse.) No change to `pinnedDatasetId`,
`loadPinnedData` body, or `addPinnedData`.

### 5. `DatasetColumnCombobox.jsx` — the list + pin UI

Reshape the single-`<input>` combobox into a list editor over
`asList(value)`:

- **Rows:** render each alternative as a row `[⇅ up/down] [📌/📍 pin] <combobox
  input> [✕]`. The input is the existing autocomplete field (same
  `buildOptions` / `triggerLazyLoad` / dropdown), editing that one entry. The pin
  icon shows pinned (`📌`, filled) when `!entry.startsWith('current')`, relative
  (`📍`, rotated) otherwise; clicking calls `toPinnedPath`/`toRelativePath` and
  rewrites that entry. Pin is disabled (greyed) when the respective transform
  returns null (unresolvable, or unreachable-for-unpin) — same affordance as the
  drop menu's locked thumbtack.
- **Add row:** a trailing empty combobox input; committing a value (select or
  Enter) **appends** a new alternative.
- **Reorder:** up/down arrows swap adjacent entries (first = highest priority).
- **Remove:** ✕ drops the entry.
- Every mutation calls `onChange(normalizeOut(newList))` so a single-entry field
  stays a bare string in the persisted JSON.
- **Drop onto an existing field** (`handleDrop`, currently replaces): **append**
  the dropped path (via the existing pinned/relative computation) as a new
  alternative instead of overwriting; the `DatasetDropMenu` thumbtack still
  chooses pinned-vs-relative for the appended entry.
- `mode` still selects process/dataset/column option sets and the
  media-type gate, unchanged.

The three field wrappers (`ProcessVersionField`, `DatasetPathField`,
`ExpressionField`) pass `value` straight through; they already forward whatever
`formData` is. `ExpressionField`'s computation-object mode is unaffected (an
object is not a reference array; `asList` only wraps strings).

### 6. Backend / MCP — no change

The multi-value array lives only inside workspace layout JSON, which the backend
stores opaquely. The `complete_*` MCP tools still complete a single path string
(the text in the row being edited), and `example_process_id` resolution is
unchanged. `resolveEditTarget` (`inUseDiffs.js`) is fed collapsed single strings
from `configRef`/`resolvedConfig`, so it is untouched. Nothing server-side needs
to know a field can hold alternatives.

## Implementation Steps

1. **`processRef.js`** — add `relativeProcessPathFromCurrent`, `toPinnedPath`,
   `toRelativePath`; add `asList` / `normalizeOut` / `chooseResolved` (here or a
   tiny `pathList.js`). Unit-test pin↔unpin round-trips for process, dataset, and
   column(+tail) paths, and the null (unresolvable / unreachable) cases.
2. **`widgets/PlotView/multiValuePaths.js`** — `referenceFieldNames(schema)` +
   `collapseConfigRefs`. Unit-test: array collapses to first-resolving string;
   none-resolve omits the param; non-reference array param is left intact; legacy
   single-string config passes through unchanged.
3. **`DatasetColumnCombobox.jsx`** — list editor (rows, add, reorder, remove,
   inline pin), `onChange(normalizeOut(...))`, drop appends.
4. **`PlotView/index.jsx`** — `resolvedConfig` memo; route `sanitizedConfig`,
   `loadPinnedData`, and the save-point effect through it. Verify `configRef`
   consumers still see single strings (they should, with no further change).
5. **`widgets/PlotView/datasetDrop.js`** — reuse `referenceFieldNames` from step
   2 for `datasetField` (or leave `datasetField` as the single-field special case
   and have `referenceFieldNames` call it — keep one definition).
6. **Docs** — note the alternatives-list + inline-pin grammar in the
   `pinnedDatasets.js` header comment and `docs/frontend/forms.md` /
   `docs/frontend/widgets.md` wherever the `current.<ds>` / `<proc>.<ver>.<ds>`
   path forms are described.

## Verification

- **Unit (Jest):** `toPinnedPath`/`toRelativePath` round-trips and null cases;
  `chooseResolved` picks the first resolving entry and returns `undefined` when
  none resolve; `collapseConfigRefs` on a synthetic layer config (reference array
  → string; none-resolve → omitted; non-reference array untouched; legacy string
  unchanged).
- **End-to-end in the running app** (a project with a chain of completed
  processes):
  - Add two alternatives to one layer's dataset field where only the **second**
    resolves for the current process; confirm the panel renders the second.
    Switch the current process so only the **first** resolves; confirm it flips
    without editing the layer. Make neither resolve; confirm the layer draws
    nothing (no stale data, no crash).
  - Click an entry's pin: a `current.*` entry becomes `<proc>.<ver>.<ds>` (+tail
    preserved) and the plot is unchanged; click again to get back the
    `current.*` form. Confirm pin is greyed/disabled for an unreachable-for-unpin
    entry.
  - Drag an upstream dataset onto a field that already has an alternative;
    confirm it **appends** (does not overwrite) and the thumbtack still chooses
    pinned-vs-relative for the new entry.
  - Reorder two alternatives with the arrows and confirm priority (which one
    wins) changes accordingly.
  - Confirm a pre-existing single-value layer renders identically and its
    persisted JSON stays a bare string after an unrelated save (no array churn).
- **InUse editing / save points** still work: with a collapsed `params.dataset`,
  lasso-edit a ChannelPlot layer and Save; confirm the right version is produced
  (the `resolveEditTarget` path is a single resolved string, as before).

## Not in this plan

- No change to `dependencies` computation/storage or to the graph-walk grammar
  itself (both landed in the predecessor plan).
- No backend / MCP changes (multi-value is a frontend layout concern; completion
  still operates on one path).
- No drag-and-drop reordering library — up/down arrows only.
- `resolveDataPath` (`colorUtils.js`) stays untouched — it reads single collapsed
  strings exactly as today.
