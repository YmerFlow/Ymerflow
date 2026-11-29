# Cross-Dataset Current Sounding (pinned datasets)

## Motivation

A common comparison is an **inverted model** shown alongside the **processed data** it was
produced from — either as two layers in one plot, or two PlotView panes. The user wants the
current-sounding bar to be shared *correctly* across them:

- Select a sounding in the processed data → the current-sounding bar appears at the **same
  xdist** in the model.
- Click in the model → the current sounding is set to the **processed-data sounding at that
  xdist**, so the selection always denotes a processed-data (current-process) sounding.

Today this only works when the two datasets share row ordering, which an inversion output and
its input generally do **not** (culled / averaged / re-gridded soundings → different row
counts and different xdist sampling). This plan makes the selection correct across differently-
shaped datasets, routing via **xdist** as `soundingMatch.js:1-8` always intended.

---

## Current behavior and why it is wrong across datasets

The current sounding is a **single workspace-global integer row index** (`ProcessContext`
`currentSounding`, stored in the URL `/s/<n>`). PlotView's `injectSounding`
(`index.jsx:41-52`) writes that **same value** into every opted-in layer's `currentSounding`
parameter, and each layer draws / picks by indexing *its own* dataset's arrays at that row:

- marker position: `markerXUniforms` → `xdist[cs]`, `markerXYUniforms` → `(x[cs], y[cs])`,
  `markerGeoUniforms` → `(gx[cs], gz[cs])` (`soundingLineMarker.js:92-127`);
- click → row: `nearestSoundingByXdist` / `pickInfo.dataIndex` (`soundingMatch.js`,
  index.jsx click handler Branch A / Branch B).

So a pinned layer indexes row `n` of **its own** dataset. If the pinned dataset does not share
row ordering with the current dataset, row `n` is a different place — the bar lands at the
wrong xdist and clicks mis-set the selection.

**Anchor decision (confirmed).** `currentSounding` stays exactly what it is: an integer row
index into the **current process's dataset** (the "reference frame"), for the selected part.
No URL / state / schema change. Because the state is global, two PlotView panes already share
it — so cross-pane model↔data sync needs no new plumbing; only the per-layer value and the
click mapping change.

**Bridging key (confirmed).** `line_id ≡ part`, and `xdist` is per `line_id`. So translating a
sounding between datasets routes on **`(line_id, xdist)`**, never `xdist` alone: match the
`line_id`, then nearest by `xdist` within that line. On a single-line curtain `line_id` is
constant and it degenerates to nearest-xdist; on a multi-line flightline map it stays within
the right line.

---

## Design

The crux: `injectSounding` already produces a **per-layer** `currentSounding`. Make that value
**the correct row for each layer's own dataset** — the global row for aligned datasets, the
bridged row for non-aligned ones (or `null` when there is no match). Then the entire GPU side
— every `marker*Uniforms` closure, every `pickInfo` — is **unchanged**: it already indexes the
layer's own arrays at `parameters.currentSounding` and already hides the marker when the value
is `null` / out of range (the `valid(cs)` guards). Symmetrically, the click handler bridges the
clicked layer's row **back** to the reference frame before storing it.

So all new logic is JS, in two places (inject = render, click = set), plus small shared
helpers. No shader edits; all layer types (2D xdist, geo map, 3D, single-sounding) are covered
by the same per-layer injection.

### 1. The reference frame (current-process flightlines)

`currentSounding` is a row index into the current process's data for the selected part. The
bridge needs that reference dataset's flightlines even in a pane that plots **only** the model
(so the model pane can place a bar for a selection made in the data pane).

- The reference flightlines come from **ProcessContext**, not from this plot's layers: the
  current-process data for `currentPart` (the same source that becomes the `current.*` child —
  `fetchedData` / `datasetCollection` in `index.jsx`). Helper
  `currentReferenceFlightlines(ctx)` → the current dataset's `flightlines` (one carrying both
  `line_id` and `xdist`), or `null` if the current process has no such dataset.
- When the current process exposes several datasets they are assumed **mutually aligned**
  (same survey / part / length) — exactly today's implicit assumption; any one with
  `line_id` + `xdist` serves as the reference.
- If there is no reference (e.g. the current process is not a flightline dataset), bridging is
  impossible: fall back to the **direct index** path (today's behavior) so nothing regresses.

### 2. Alignment predicate (chooses direct vs bridge, per layer)

Per the confirmed rule, a layer's dataset is **aligned** to the reference iff:

> **same part name** as the current selected part **AND** **same row count** as the reference.

```
aligned(layer) =
  isCurrentPath(layer.dataset)            // "current.*" → always aligned (it IS the reference)
  || ( layerPartName(layer) === currentPart
       && rowCount(layerFlightlines) === rowCount(referenceFlightlines) )
```

- `currentPart` comes from ProcessContext (may be `"all"`; then the reference is all lines
  concatenated and row count is the total — still well-defined, and the bridge is line-keyed).
- `layerPartName`: for a pinned path that **follows** the selected line (no part 4th segment,
  or a 4th segment that is a column) the part name is `currentPart` by construction; for a
  **fixed-part** pin (`<proc>.<ver>.<ds>.<part>`) it is that part. In practice the resolved
  part name is already carried by the loaded pinned entry (`pinnedDatasets.js` `pinnedEntries`
  → `{ path, part, name }`); drive the predicate off that rather than re-parsing paths.
- `rowCount(fl)` = `fl[firstColumn].length` (one row per sounding).

**Aligned → direct index** (today's behavior, no cost): inject the global `currentSounding`.
**Not aligned → bridge** (section 3).

The part-name check is what guards the length-equality coincidence (a fixed-part pin of a
*different* line that happens to have the same number of soundings): different part name →
bridge, and the bridge's `line_id` match then yields no row for a non-overlapping line → marker
hidden, which is the honest result.

### 3. The `(line_id, xdist)` bridge

One helper in `soundingMatch.js`, used in both directions:

```
// Row in dstFlightlines corresponding to row srcRow of srcFlightlines, matched on
// (line_id, xdist). Returns a row index, or null (no such line / no rows / non-finite).
bridgeSounding(srcFlightlines, srcRow, dstFlightlines) -> number | null
```

- Read `line = lineIds(src)[srcRow]`, `x = xdist(src)[srcRow]`.
- Among `dst` rows with `lineIds(dst)[i] === line`, return the one minimizing `|xdist(dst)[i] − x|`.
- `null` when `src`/`dst` lack `line_id`/`xdist`, the line is absent in `dst`, or values are
  non-finite.

Centralize the column access already open-coded in `ResistivityCurtain.js:80`:

```
lineIds(fl) = fl.line_id ?? fl.LINE ?? fl.Line ?? fl.linenumber
xdist(fl)   = fl.xdist   // flightlines.xdist (quantity kind xdist_m)
```

**Performance.** `injectSounding` runs on every sounding change (including a drag), for every
non-aligned layer, so a linear nearest-scan per frame is wasteful. Memoize a per-flightlines
**line index** — a `WeakMap<flightlines, Map<line_id, {rows, xs}>>` with `xs` sorted — built
lazily on first bridge and reused (flightlines arrays are stable per load). Then each bridge is
a binary search within the line. For the click path a single linear scan is fine (as today).

### 4. Render direction — per-layer injection (`injectSounding`)

Change `injectSounding(config, data, value)` → `injectSounding(config, rawData, value, ref)`
where `ref` is the reference flightlines (section 1). For each opted-in layer:

```
layerFl = resolveDataPath(rawData, params.dataset)?.flightlines
perLayerSounding =
    (ref == null || aligned(layer)) ? value
                                    : bridgeSounding(ref, value, layerFl)   // may be null
inject { ...params, [name]: perLayerSounding }
```

- Both existing call sites (the rebuild effect and the `useEffect([currentSounding])` fast
  path) pass the plot's `_rawData` and `ref`. The fast path still classifies as `'uniforms'`
  (only the `currentSounding` param changes), so **no rebuild** — the memoized line index keeps
  it cheap.
- A `null` per-layer value is already handled everywhere by the `valid(cs)` guards → marker /
  single-sounding geometry hidden for that layer. Nothing else to do.
- Aligned and current layers get the global value verbatim → byte-identical to today.

### 5. Set direction — bridge the click back to the reference frame

Both click paths currently resolve a row **in the clicked layer's dataset** and call
`_setCurrentSounding(row)`. Wrap that store so a non-aligned clicked layer's row is bridged
**back** to the reference frame first:

```
setSoundingFromLayerRow(clickedLayerFlightlines, clickedRow):
    row = (ref == null || alignedFl(clickedLayerFlightlines))
            ? clickedRow
            : bridgeSounding(clickedLayerFlightlines, clickedRow, ref)   // may be null
    if (row != null) setCurrentSounding(row)
```

- **Branch A (xdist plots** — ChannelPlot, RC2D, RCLines, GateAnomaly, `index.jsx` click
  handler): it already finds the first xdist layer and `nearestSoundingByXdist(xdist,
  coords.xdist_m)` → `clickedRow` in **that layer's** dataset. Feed that through
  `setSoundingFromLayerRow(thatLayerFlightlines, clickedRow)` instead of
  `_setCurrentSounding(clickedRow)`. (Overlaid xdist layers share the x-axis / line, so using
  the first is unchanged from today, now followed by a bridge.)
- **Branch B (geo plots** — FlightlinePlot, RC3D, via `selectSoundingOnClick`): `result.
  dataIndex` is a row in the clicked layer's dataset → `setSoundingFromLayerRow(clickedLayer
  Flightlines, result.dataIndex)`. `selectSoundingOnClick` gains access to the clicked layer's
  flightlines (via `plot._rawData` + `parameters.dataset`) and the reference.
- When the clicked layer is current/aligned, the bridge is identity → today's behavior.

### 6. Single-sounding views (SoundingPlot / SoundingResistivityPlot)

These sample nD columns at `u_currentSounding` to draw one full sounding. They are covered by
the **same per-layer injection** (section 4): a layer bound to a non-aligned pinned dataset
receives the bridged row and shows the matching sounding; a `null` (no line match) must render
**nothing** (offscreen) — verify the existing `cs` validity / NaN-offscreen path treats `null`
as "no sounding", same as the markers.

### 7. No shader / pickInfo changes

`soundingLineMarker.js` (all three `marker*Uniforms`), every layer's `pickInfo`, and the marker
vert/frag branches are **unchanged**. They already index the layer's own arrays at
`parameters.currentSounding` and hide on invalid/out-of-range. This is what lets every layer
type (2D xdist, 2D geo map, 3D geo, single-sounding) work from one JS change.

---

## Resolved design decisions

- **Anchor** — `currentSounding` stays an integer row index into the current-process dataset;
  no URL/state/schema change (section, Motivation).
- **Bridge key** — `(line_id, xdist)` with `line_id ≡ part`; never xdist alone (section 3).
- **Branch selector** — same part name **and** same row count → direct index; else bridge
  (section 2), exactly the user's rule.
- **Scope** — all layer types in v1 (2D xdist curtains, flightline map, 3D curtain,
  single-sounding), achieved via per-layer injection with **no shader changes** (section 7).
- **Reference source** — the current-process flightlines from ProcessContext, so a pane
  showing only the model still places the bar (section 1); no reference → direct-index
  fallback.
- **No-match behavior** — a bridged `null` hides the marker / single-sounding for that layer
  (honest "not comparable here"); it never draws at a wrong place.

---

## Acceptance criteria

- With an inverted model pinned beside its processed data (different row counts): selecting a
  sounding in the data shows the bar at the **same xdist** in the model; clicking in the model
  sets the current sounding to the processed-data sounding at that xdist.
- Works across **two separate panes** (model-only pane + data-only pane) as well as two layers
  in one plot.
- Multi-line flightline map: the bar tracks within the correct `line_id`; a click selects the
  sounding on the clicked line.
- Aligned datasets (same part name + same row count, e.g. a straightforward per-sounding
  inversion) behave **exactly as today** (direct index; byte-identical injected config).
- A pinned dataset with no matching line / no overlap shows **no** current-sounding marker
  (rather than a misplaced one).
- Sounding changes still hit the gladly **uniforms fast path** (no `_initialize()`); dragging
  the selection stays smooth (memoized line index).
- `showCurrentSounding` off still hides the marker everywhere; saved layout still never
  contains `currentSounding`.

---

## File-by-file task list

**Frontend — shared helpers**
- `frontend/src/widgets/PlotView/soundingMatch.js`
  - `lineIds(fl)` / `xdist(fl)` column accessors (centralize the `ResistivityCurtain.js:80`
    idiom).
  - `bridgeSounding(srcFl, srcRow, dstFl)` with a memoized per-flightlines line index
    (`WeakMap` + binary search).
  - Update the header comment (lines 1-8): the deferred xdist translation is now implemented
    here.

**Frontend — PlotView plumbing**
- `frontend/src/widgets/PlotView/index.jsx`
  - `currentReferenceFlightlines(ctx)` from the current-process data for `currentPart`.
  - `injectSounding(config, rawData, value, ref)` — per-layer: aligned/current → `value`,
    else `bridgeSounding(ref, value, layerFl)` (section 4). Update both call sites (rebuild
    effect + `useEffect([currentSounding])` fast path) to pass `_rawData` and `ref`.
  - `aligned(layer)` predicate using the loaded pinned entry's resolved part name + row counts
    vs `currentPart` / reference (section 2).
  - Click handler **Branch A**: route the resolved row through
    `setSoundingFromLayerRow(thatLayerFlightlines, row)` (bridge-to-reference) instead of
    `_setCurrentSounding(row)`.
- `frontend/src/widgets/PlotView/soundingMatch.js`
  - `selectSoundingOnClick` (**Branch B**): bridge `result.dataIndex` from the clicked layer's
    dataset to the reference before `_setCurrentSounding` (needs clicked-layer flightlines +
    reference).

**Frontend — verify (no code expected)**
- `soundingLineMarker.js`, each `elements/*.js` `pickInfo` and marker branch: confirm
  **unchanged** and that `null` per-layer sounding hides the marker / single-sounding geometry
  (section 7, 6).

**Tests**
- `soundingMatch.test.js`: `bridgeSounding` — same-line nearest-xdist, line match required,
  no-overlap → `null`, identity when src === dst.
- A PlotView-level test (or extend existing) for: aligned → direct index unchanged;
  non-aligned → injected per-layer bridged row; click in a non-aligned layer stores the
  bridged reference row.

---

## Risks

- **Reference selection when a current process has several datasets.** We assume they are
  mutually aligned (as today). If a process ever exposes misaligned current datasets, the
  reference choice matters; out of scope here, but note it.
- **Drag performance.** The per-frame bridge must use the memoized sorted line index, not a
  linear scan, or dragging a selection across a large pinned model stutters. Covered by
  section 3; verify on a large dataset.
- **`line_id` column naming.** Relies on `line_id`/`LINE`/`Line`/`linenumber`. A dataset with a
  differently-named line column bridges to `null` (marker hidden) rather than misplacing —
  acceptable, but worth a console warning when a non-aligned pinned dataset lacks a resolvable
  `line_id`.
- **"all" part.** With `currentPart === "all"` the reference is all lines concatenated; the
  line-keyed bridge handles it, but row-count equality for alignment then means equal *total*
  soundings — verify the aligned fast path still matches intent for multi-line "all" views.
