# InUse Flag Editor — GPU Diff Path

## Motivation

After the O(n²) reducer fix, lasso edits still take ~1 s. The remaining latency is from
`plot.update()` triggering `createLayer()` on every edit: ~500 k inuse_state values are
recomputed from JS Map lookups and re-uploaded to the GPU.

The fix is to make the diff GPU-resident so:
1. The selection handler writes directly to GPU textures — no CPU loop, no Map mutations.
2. `createLayer()` never runs on a diff edit — only `plot.scheduleRender()` is needed.
3. The vertex shader reads the diff texture and computes inuse_state on-chip.

---

## gladly capabilities this plan relies on (now shipped in 0.0.30)

The three gladly primitives this plan was written against are now available, so the
"Required gladly change" below is no longer a prerequisite — it is a documented API:

- **`ColumnData` instances are accepted directly as layer attribute values.** A `Selection`
  implements `ColumnData` and can be passed as an attribute value in a layer spec or a
  computation input (`deps/gladly/docs/user-api/Selection.md`, `.../user-api/Data.md`). Our
  `DiffColumn` subclasses the same base and is passed the same way — no change to gladly's
  `Layer.js` is needed. The base class lives at `src/data/ColumnData.js`; the reference
  subclass is `src/selection/SelectionColumn.js`.
- **The `ColumnData.resolve(path, regl)` contract is exactly what this plan assumed.** It
  returns `{ glslExpr, textures }`, where `SelectionColumn.resolve` returns
  `{ glslExpr: 'sampleColumn(${path}, a_pickId)', textures: { [path]: tiles.map(t => () => t.texture) } }`.
  `DiffColumn.resolve` mirrors this verbatim. `sampleColumn` GLSL is injected automatically
  (`SAMPLE_COLUMN_GLSL`).
- **Per-sublayer `selection` override.** A gpu-layer returned by `createLayer` may carry its
  own `selection` field: `'none'` opts it out of all selections, a name re-points or
  introduces a selection (`deps/gladly/docs/extension-api/LayerTypes.md`,
  `.../plans/done/per-sublayer-selection-name.md`). This matters for ChannelPlot: the
  always-present decoration sublayers (e.g. `SoundingMarker`) must set `selection: 'none'` so
  they never dilute the `inuse_brush` mask — otherwise a lasso returns a mask longer than the
  data and the per-vertex blend below reads the wrong tiles.
- **Selection writes auto-schedule a render.** `SelectionRegistry` wires `col._onWrite` to
  `scheduleRender()` on every consumer plot, so writing the shared `inuse_brush`
  `SelectionColumn` already re-renders without a `plot.update()`. The same is true for any
  write to our `DiffColumn`'s FBOs followed by `plot.scheduleRender()`.

---

## New Diff Representation

Replace `inMemoryDiffs[dsName][channel]: Map<gateKey, Map<soundingIdx, 0|1>>` with a
**`DiffColumn`** — a custom `ColumnData` subclass (base at `src/data/ColumnData.js`) — per
(dsName, channel).

`DiffColumn` has the same tile layout as the `inuse_brush` SelectionColumn (one FBO+texture
per gate, N vertices per tile where N = nSegs × 2). It stores a 3-state value per vertex:

| Texel value | Meaning |
|---|---|
| 0.0 | No override (pass-through) |
| 1.0 | Manually enabled |
| 2.0 | Manually disabled |

A single texture per tile is sufficient (no need for two separate enabled/disabled columns).
The texture format is the same 4-packed RGBA float as `SelectionColumn`.

`DiffColumn` lives in a React **ref** on PlotView (not in React state) because it holds live
WebGL objects that must share `plot.regl`'s context. It is keyed by `"${dsName}::${channel}"`.

---

## GPU Blend on Selection

Replace the selection handler's JS loop + `applyInMemoryEdit` with a regl draw call.

For each active ChannelPlot layer with `inUseMode`, and for each tile `t`:

```
framebuffer = diffCol.tiles[t].fbo
draw fullscreen quad:
  u_sel   = inuse_brush selection tile t texture
  u_diff  = current diff tile t texture
  u_value = 1.0 (enable) | 2.0 (disable) | 0.0 (clear)

  fragColor[i] = sel[i] > 0.5 ? u_value : diff[i]
```

After all tiles are drawn, call `plot.scheduleRender()` — no React state update, no
`plot.update()`, no `createLayer()` re-run.

The fragment shader must use the same 4-packed texel layout as `SelectionColumn` so
`sampleColumn` can read back the result correctly in the vertex shader.

---

## ChannelPlot Shader Changes

Remove the CPU-computed `inuse_state` Float32Array attribute. Replace with:

- `in float inuse_raw` — original per-vertex InUse value (0 or 1), still a CPU Float32Array
  from `InUse_${channel}` layer data. This data never changes after load so it only uploads
  once.
- `diff` — the `DiffColumn` for this (dsName, channel), passed as a per-tile texture attribute.

In the vertex shader:

```glsl
float diff_val = sampleColumn(diff, a_pickId);   // 0=none, 1=enabled, 2=disabled
float state;
if      (diff_val > 1.5) state = 3.0;  // manually disabled
else if (diff_val > 0.5) state = 1.0;  // manually enabled
else                     state = inuse_raw > 0.5 ? 0.0 : 2.0;  // auto
vInuseState = state;
```

`inuse_state` is removed as a declared `in` attribute; `inuse_raw` and `diff` replace it.

### gladly support (already available — no gladly change needed)

As of gladly 0.0.30, `createLayer` attribute values already accept `ColumnData` instances
(including `SelectionColumn` and our `DiffColumn`) alongside `Float32Array` and
computed-attribute expression objects. gladly calls `.resolve(path, regl)` to get the
`{ glslExpr, textures }` injection — the same path built-in layer types and `Selection` use.
So the `diff` attribute is simply the `DiffColumn` instance; gladly injects
`sampleColumn(diff, a_pickId)` and binds the per-tile textures for us. Step 3 of the
Implementation Steps (the gladly `Layer.js` change) is therefore already done upstream.

---

## Undo

Snapshots are CPU Float32Array arrays, taken before each GPU draw:

```
snapshot[dsName][channel][t] = readPixels(diffCol.tiles[t].fbo)   // Float32Array
```

Stored in a ref on PlotView (not React state). On undo, re-upload via
`diffCol.upload(snapshot)` and call `plot.scheduleRender()`.

This is slower than the hot path (readPixels is a GPU stall) but undo is rare and
user-initiated so synchronous latency is acceptable.

---

## Edit Statistics for InUseEditor

The InUseEditor widget currently iterates `inMemoryDiffs` Maps to compute counts. With
GPU-resident diffs, counts are maintained as a plain integer React state on ProcessContext:

- Increment by the number of selected vertices after each GPU draw (known from
  `sel.arrays` element count without iterating the full array — just sum non-zero counts,
  which is cheap via `TypedArray.reduce` or tracked during the blend shader dispatch).
- Reset to 0 on save or clear-all.
- Decrement on undo by storing the delta alongside each undo snapshot.

The exact enabled/disabled split shown in the widget ("↑ N enabled, ↓ N disabled") can be
derived cheaply from the action type and delta, or dropped in favour of just a total count.

---

## Save (`saveAllDiffs`)

On save, read back each DiffColumn tile to CPU:

```
arrays[t] = readPixels(diffCol.tiles[t].fbo)   // Float32Array of 3-state values
```

Convert to the existing JSON diff format (sparse gate×sounding entries with values 1/0/NaN),
then call the existing upload + new-process-version logic unchanged.

Readback is a GPU stall but save is user-initiated and infrequent.

---

## ProcessContext Changes

| Item | Before | After |
|---|---|---|
| `inMemoryDiffs` | `Map<gateKey, Map<soundingIdx, 0\|1>>` per dsName+channel | Removed from hot path; kept only as undo snapshot storage in PlotView ref |
| `applyInMemoryEdit` | Reducer dispatch (JS Maps) | Removed; replaced by GPU draw in PlotView selection handler |
| `inUseAction` | React state | Unchanged |
| `undoLastEdit` | Pops Map snapshot from history | Changed to read from PlotView's undo ref; PlotView registers an undo callback with ProcessContext on mount |
| `saveAllDiffs` | Serialises Maps | Changed to read from PlotView's DiffColumns; PlotView registers a save callback with ProcessContext on mount |
| `pendingEditCount` | Computed from Map iteration | Cheap integer React state, updated after each GPU draw |

PlotView registers `{ undo, save }` callbacks with ProcessContext on mount (via a new
`registerDiffCallbacks(dsName, channel, { undo, save })` helper) so InUseEditor can still
trigger them without knowing about GPU objects.

---

## Implementation Steps

1. **`DiffColumn` class** (`frontend/src/widgets/PlotView/DiffColumn.js`)
   - Subclass of `ColumnData`, same tile structure as `SelectionColumn`
   - Constructor: `(regl, tileSizes)`
   - Methods: `clear()`, `upload(arrays)`, `resolve(path, regl)`, `toTexture(regl)`
   - `resolve()` returns `{ glslExpr: 'sampleColumn(path, a_pickId)', textures: ... }`
     identical to `SelectionColumn.resolve()`

2. **GPU blend utility** (`frontend/src/widgets/PlotView/blendDiff.js`)
   - `blendDiff(regl, selCol, diffCol, value)`
   - One regl program (compiled once, cached); draws a fullscreen quad per tile
   - Handles the 4-packed texel format

3. **Gladly: `ColumnData` attribute support** — ✅ already shipped in gladly 0.0.30. No work
   needed; `createLayer` resolves `ColumnData` attribute values via `.resolve(path, regl)`.

4. **PlotView selection handler** — replace JS loop with `blendDiff` call + `scheduleRender()`

5. **ChannelPlot** — replace `inuse_state` Float32Array with `inuse_raw` + `diff` attributes;
   update vertex shader. Give any decoration/marker sublayers `selection: 'none'` so the
   `inuse_brush` mask stays exactly the length of the data (gladly per-sublayer selection,
   new in 0.0.30).

6. **PlotView** — manage `DiffColumn` ref, register undo/save callbacks with ProcessContext

7. **ProcessContext** — add `registerDiffCallbacks`, `pendingEditCount`; remove
   `inMemoryDiffs` and `applyInMemoryEdit`

8. **InUseEditor** — switch stats display from Map iteration to `pendingEditCount`

---

## What Is Not Changing

- The libaarhusxyz diff JSON format and the save API call
- InUseEditor widget UI and keyboard shortcuts
- The `inUseAction` / `setInUseAction` state in ProcessContext
- ChannelPlot's 4-state visual encoding and fragment shader
- The undo UX (Ctrl+Z still works, just backed by GPU readback instead of Map snapshot)
