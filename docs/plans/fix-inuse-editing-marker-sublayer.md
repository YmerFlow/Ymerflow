# Fix InUse editing: move the current-sounding marker to its own sublayer

## Motivation

In a `ChannelPlot` / `GateAnomalyPlot` with `inUseMode` on, Shift+drag draws a lasso but
**nothing gets enabled/disabled** — regardless of the Enable/Disable/Clear mode. The selection
is drawn, the subscriber fires, but every edit is silently dropped.

## Root cause

The two editable layers each draw an **always-present current-sounding marker** baked into the
*same* gpu-layer as the data:

- `ChannelPlot` (`frontend/src/widgets/PlotView/elements/ChannelPlot.js:173-181`) appends the
  marker as an **extra tile** after the per-gate tiles → the layer has `gateKeys.length + 1`
  tiles.
- `GateAnomalyPlot` (`.../GateAnomalyPlot.js:255-259`, `appendMarkerInstance`) appends the
  marker as an **extra instance** → `instanceCount = nCells + 1`.

When a lasso completes, gladly rebuilds the selection mask to match the layer's **real GPU
geometry** (`SelectionPipeline.runLasso` + `Plot.js` `_tileSizes`), so the mask gladly hands
back includes the marker element. The InUse subscriber then rejects it, because its
data-fitting checks are strict-equality ownership tests (they exist so one selection channel
shared by multiple layers in a pane only applies the mask to the layer it actually fits):

- `frontend/src/widgets/PlotView/index.jsx:420` — ChannelPlot branch requires
  `arrays.length === gateKeys.length`; it gets `gateKeys.length + 1` → `entries = null`.
- `frontend/src/widgets/PlotView/inUseEdits.js:48` — `cellEditEntries` requires
  `mask.length === nSoundings * gateKeys.length`; it gets `+ 1` → returns `null`.

Both paths log `"[InUse] the selection does not fit the <…> layer …"` (`index.jsx:422-425`)
and `continue` — so no edit is applied. The off-by-one does **not** shift the selection onto
neighbours; it trips an all-or-nothing "this mask isn't mine" guard, which is why the result is
*nothing* rather than *wrong things*. This is a regression from adding the marker to both
layers (`soundingLineMarker.js`); the InUse code was never updated for it.

## Design decision

Make the data sublayer contain **only the data again**, so the strict guards pass *for the
right reason* (no marker-aware slicing sprinkled through the edit path). The marker becomes a
**separate sublayer** of the same layer type that **opts out of the selection**:

- Keeps the marker an internal part of `ChannelPlot` / `GateAnomalyPlot` — it does **not**
  surface as its own entry in the layer list / config editor (rejected alternative: a separate
  *config* layer, which would be user-visible duplication).
- The marker sublayer reuses the layer type's existing shader (the `isMarker` branch and
  `u_marker*` uniforms already live there) and the same `primitive`, so gladly's shared
  per-LayerType draw command and "statics bake from the first sublayer" rule are satisfied.

### Why this needed a gladly change first (now shipped)

Before gladly 0.0.30 a sublayer could not opt out of a selection: gladly assigned the selection
name from the config layer's shared `parameters.selection` to **every** sublayer. If the marker
sublayer inherited `inuse_brush`, it and the data sublayer would **share one `SelectionColumn`**
(keyed `(plot data, 'inuse_brush')`) and each would rebuild that column to its own tile layout
every frame — the marker (rendered last) would leave the column shaped like the marker and wipe
out the data tiles. So the marker sublayer must carry `selection: 'none'`, which requires the
per-sublayer selection hook.

**Prerequisite — ✅ shipped.** gladly 0.0.30 adds the per-sublayer `selection` override: a
gpu-layer returned by `createLayer` may set its own `selection` field — `'none'` opts out, a
name re-points/introduces, absent inherits `parameters.selection`. The per-sublayer value wins
over `parameters.selection`. See `deps/gladly/docs/extension-api/LayerTypes.md`
("Selection (opting a sublayer in or out)") and the completed plan
`deps/gladly/docs/plans/done/per-sublayer-selection-name.md`. The `frontend/package.json` bump
to `^0.0.30` is done (installed + vite restarted), so this plan is now **unblocked** — only the
frontend changes (§3, §4) remain.

## Changes

### 1. gladly (prerequisite) — ✅ done
Shipped in `gladly-plot` 0.0.30: per-sublayer `selection` field, `'none'` = opt out. See
`deps/gladly/docs/plans/done/per-sublayer-selection-name.md` and the documented contract in
`deps/gladly/docs/extension-api/LayerTypes.md`.

### 2. `frontend/package.json` — ✅ done
Bumped `gladly-plot` `^0.0.29` → `^0.0.30`, `npm install` (resolves `gladly-plot@0.0.30`), vite
dev server restarted (dependency changes are not hot-reloaded).

### 3. `frontend/src/widgets/PlotView/elements/ChannelPlot.js`
- Stop pushing the marker tile into the data sublayer's attribute arrays (drop the
  `markerLineTile` append at ~173-181).
- Return **two** sublayers: `[dataLayer, markerLayer]`.
  - `dataLayer` — the per-gate tiles only (first sublayer → its `primitive: 'lines'` and
    statics bake). Inherits `parameters.selection` (`inuse_brush` when editing).
  - `markerLayer` — a single 2-vertex `markerLineTile`, `primitive: 'lines'`,
    `selection: 'none'`, plus `...markerXUniforms(parameters, xdist)`. Same shader via the
    shared LayerType vert/frag.
- Both sublayers must still bind `markerXUniforms` (the shared shader references the marker
  uniforms even where `isMarker == 0`).

### 4. `frontend/src/widgets/PlotView/elements/GateAnomalyPlot.js`
- Drop `appendMarkerInstance`; the data sublayer's `instanceCount` returns to `nCells`.
- Return `[dataLayer, markerLayer]` where `markerLayer` is a single marker **instance**
  (`instanceCount: 1`, `isMarker: 1`, same instanced attributes/divisors, `primitive:
  'triangles'`, `vertexCount: 6`), `selection: 'none'`, with `markerXUniforms`.

### 5. No change to the InUse edit path
Leave the strict guards as-is:
- `index.jsx:419-421` (`arrays.length === gateKeys.length`).
- `inUseEdits.js:48` (`mask.length !== nSoundings * gateKeys.length`).
With the marker gone from the data sublayers, `arrays.length === gateKeys.length` and
`mask.length === nSoundings * gateKeys.length` hold exactly, so edits apply.

## Interaction / pick check (confirm during implementation)

`ChannelPlot` / `GateAnomalyPlot` are xdist-axis plots, so sounding selection on click goes
through the **coordinate** branch (`index.jsx:363-373`, `coords.xdist_m`), **not** GPU pick /
`onClick`. Splitting the marker into its own sublayer therefore does not change click→sounding
behaviour. The only visible effect of clicking the marker bar is the pick-readout status line
showing the marker sublayer's attributes — harmless. If we want it fully clean, tag the marker
gpu-layer (e.g. `_isMarker: true`) and early-return from `pickInfo`; treat as optional polish.

## Testing / verification

1. **Unit** (`inUseEdits.test.js`): extend to assert that a mask sized exactly to the gate /
   cell geometry (no `+1`) yields the expected entries; keep a case asserting a `+1` mask
   (foreign / stale) is still rejected (the ownership guard must stay strict).
2. **Manual, both layers**: open the failing workspace, set Disable, Shift+drag over segments
   (ChannelPlot) and over cells (GateAnomalyPlot) → selected soundings turn manually-disabled
   (state 3, red). Enable re-enables (state 1, green); Clear reverts. Save persists. Confirm
   the console no longer logs `"the selection does not fit"`.
3. **Marker intact**: the current-sounding bar still renders and still tracks the current
   sounding via the uniform fast-path in both layers (no rebuild on sounding change).
4. **Regression**: a non-editing plot (no `inUseMode`) still renders data + marker unchanged.

## Out of scope

- The general "sublayer introduces a brand-new selection name" gladly capability (see the
  gladly plan's Future work). This plan needs only opt-out.
- Any change to how edits are stored, diffed, or saved (`inUseDiffs.js`, `ProcessContext`).
