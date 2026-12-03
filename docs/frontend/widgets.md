# Widget System

YmerFlow's frontend uses a flexible widget system where each pane in the layout can display different types of content. Widgets are React components that can be dragged, dropped, and rearranged within the Flexout layout system.

## Widget Basics

### What is a Widget?

A widget is a React component that:
- Renders content in a layout pane
- Has a static `title` property for display in menus
- Can access global state via React Context
- Can be instantiated multiple times in different panes

### Widget Registration

Widgets are not a static object — they're contributed through the plugin hook registry so that both built-in widgets and plugin-provided widgets can merge into the same list. `frontend/src/App.jsx` registers the built-ins via `registerHook('widgets', ...)`:

```javascript
import { registerHook, hooks } from './plugins/hooks';

// ── Register built-in widgets ─────────────────────────────────────────────────
registerHook('widgets', () => [
  { name: 'PlotView',          component: PlotView },
  { name: 'FlowView',          component: FlowView },
  { name: 'ProcessEditor',     component: ProcessEditor },
  { name: 'EnvironmentView',   component: EnvironmentView },
  { name: 'ProcessLog',        component: ProcessLog },
  { name: 'ProcessProgress',   component: ProcessProgress },
  { name: 'Export',            component: Export },
  { name: 'ProcessInfo',       component: ProcessInfo },
  { name: 'AEMModelSimulator', component: AEMModelSimulator },
  { name: 'InUseEditor',       component: InUseEditor },
  { name: 'PluginManager',     component: PluginManager },
]);
```

A `buildWidgets()` function turns all registered `{ name, component }` entries into the `{ name: Component }` map the layout system consumes:

```javascript
function buildWidgets() {
  const map = Object.fromEntries(
    hooks.run.widgets().map(({ name, component }) => [name, component])
  );
  window.__ymerflow_widgets = map;
  return map;
}
```

`buildWidgets()` is called again after plugins finish loading (see the `useEffect` inside `AuthenticatedApp` in `App.jsx`), so any widgets a plugin registers via its own `registerHook('widgets', ...)` call are merged in alongside the built-ins before the app renders.

**See:** `frontend/src/App.jsx` - look for the `registerHook('widgets', ...)` call and `buildWidgets()`.

## Creating a New Widget

### Basic Widget Template

```javascript
// MyWidget.jsx
import React, { useContext } from 'react';
import { ProcessContext } from '../ProcessContext';

function MyWidget() {
  const { processes, activeProcess } = useContext(ProcessContext);

  return (
    <div style={{ padding: '10px' }}>
      <h3>My Custom Widget</h3>
      <p>Active process: {activeProcess?.processId || 'None'}</p>
      {/* Your widget content here */}
    </div>
  );
}

// IMPORTANT: Set the static title property
MyWidget.title = "My Widget";

export default MyWidget;
```

### Register the Widget

Import it in `App.jsx` and add it to the `registerHook('widgets', ...)` call:

```javascript
import MyWidget from './widgets/MyWidget';

registerHook('widgets', () => [
  // ... existing widgets
  { name: 'MyWidget', component: MyWidget },
]);
```

The widget will now appear in the dropdown menu of every pane.

## Built-in Widgets

### FlowView

Visual graph of processes and their dependencies.

**Features:**
- ReactFlow-based node graph
- Shows process connections (input → process → output)
- Click node to set as active process
- Drag nodes to rearrange layout
- Auto-layout on process changes

**Usage:**
```javascript
const { processes, activeProcess, setActiveProcess } = useContext(ProcessContext);
```

**Key interactions:**
- Click process node → sets active process
- Drag nodes → repositions in graph
- Zoom/pan → navigate large graphs

### ProcessEditor

Dual-mode editor for creating and editing processes.

**Mode 1: Create Mode** (no active process)
- Select process type from dropdown
- Configure resources (CPU, memory, deadline)
- See estimated max cost
- Fill parameter form (JSON Schema-based)
- Submit to create process

**Mode 2: Edit Mode** (active process selected)
- View current process parameters
- Edit parameters
- Create new version with changes
- View output datasets

**Features:**
- JSON Schema form rendering via @rjsf/core
- Custom fields for dataset selection
- Resource validation
- Cost calculation
- Version history

**Data Access Pattern:**
```javascript
const { processes, activeProcess } = useContext(ProcessContext);

// Find the full process object
const process = processes.find(p => p.id === activeProcess?.processId);

// Access process data directly
const version = process?.versions[activeProcess?.version];
const outputs = version?.outputs;  // { "output_name": "url" }
const parameters = version?.parameters;
const state = version?.state;  // "pending", "running", "completed", "failed"
```

### ProcessLog

Real-time log viewer with WebSocket streaming.

**Features:**
- Live log updates via WebSocket
- Filter by process
- Status badges (Queued, Running, Done, Failed)
- Auto-scroll to latest
- Persistent log history

**Implementation:** See `frontend/src/widgets/ProcessLog.jsx` - uses WebSocket connection to backend for real-time log streaming.

### EnvironmentView

Table of processing environments (Docker images with registered process types) available in the project.

**Features:**
- Lists environments with name, Docker image, creator (process or bootstrap), and creation time
- Click a row to open a details modal
- Points users at the `create_environment` process type for creating new environments

**Implementation:** See `frontend/src/widgets/EnvironmentView.jsx`.

### ProcessProgress

Live plot of numeric progress values a running process reports in its logs.

**Features:**
- Parses a `##STATUS##<json>` tag out of log messages to extract numeric fields
- Streams log entries over WebSocket while the process is queued/running, falls back to a REST fetch once finished
- Dropdown to pick which numeric field to plot on the y-axis (x-axis is entry index)
- Renders via a `gladly-plot` `Plot` instance with a custom `ProgressLinePlot` layer type, same GPU pipeline PlotView uses

**Implementation:** See `frontend/src/widgets/ProcessProgress.jsx`.

### Export

Browsable tree of a process version's output datasets and their underlying files, for downloading.

**Features:**
- Fetches each dataset referenced in `process.versions[x].outputs` via `getDataset()`
- Renders a collapsible tree of dataset → parts → files, mirroring the dataset's `parts` structure
- Each file is a direct download link

**Implementation:** See `frontend/src/widgets/Export.jsx`.

### ProcessInfo

Read-only YAML-style dump of the active process's configuration and current version data.

**Features:**
- Merges the process object and its active version object (minus noisy fields like `versions`, `flow_x`, `flow_y`) and renders them as indented YAML-like text
- Auto-linkifies any URLs found in the dumped values (e.g. output dataset URLs)

**Implementation:** See `frontend/src/widgets/ProcessInfo.jsx`.

### AEMModelSimulator

Interactive editor for hand-building or editing synthetic AEM (airborne electromagnetic) resistivity models, for testing inversions against known models.

**Features:**
- Create a new synthetic flightline/model or load an existing one from a process's XYZ output
- Canvas-based brush painting of resistivity values and terrain, with adjustable brush radius/sharpness and colormap
- Add additional flightlines to a model, and save the edited model back out as an XYZ dataset

**Implementation:** See `frontend/src/widgets/AEMModelSimulator/index.jsx` and its supporting dialogs/canvas components in the same directory.

### InUseEditor

Companion control panel for bulk-editing per-sounding, per-gate "in use" flags on AEM data, driven by lasso selections made in a `PlotView` pane's `ChannelPlot` or `GateAnomalyPlot` layers (see [In-use editing layers](#in-use-editing-layers)).

**Features:**
- Two layouts, chosen from the pane's shape: one row when the pane is wider than it is tall, one column when it is taller than wide (a narrow side pane). The root fills the pane and a `ResizeObserver` on it picks the layout, so nothing is set or saved. The row wraps in a narrow pane: the title, Enable / Disable / Clear, Ctrl+Z, a divider, the shape picker, the band width while the band is picked, the edit count, and "?" and Save at the right end. The row's right padding, or in the column the title's, keeps clear of a compact pane's corner chevron. In the column everything stacks, one shape per line, with "?" above Save.
- Enable/Disable/Clear action modes, selectable via buttons or keyboard shortcuts (E/D/C). Each button shows its whole word with the key letter underlined, and its tooltip gives the name and key.
- Shape picker: seven buttons for gladly's lasso modes, in key order Lasso (1), Rectangle (2), Triangle (3), Polygon (4), Circle (5), Ellipse (6) and Band (7). Each shows its key digit small in the top-left corner and a drawn outline icon (`frontend/src/widgets/inUseShapes.jsx`, one inline SVG per shape in the text color, so it turns white on the active button); its tooltip gives the name, key and gesture. The "?" carries the full hint. The shape and the band width [m along `xdist`, default 100] are `selectionShape` and `selectionBandWidth` in `ProcessContext`, not saved; `PlotView` passes them to `plot.setLassoMode()`, which changes the shape at run time without rebuilding the plot.
- Undo last edit (Ctrl+Z) and save the changed in-memory edits back to the processes that made the datasets (see [Saving edits](#saving-edits))
- Shows a short edit count (edits, enabled, disabled) in the row's spare width, cut short with an ellipsis as the pane narrows and moved to a second line, beside "?" and Save, once less than 40 px is left for it; its tooltip gives the full figures, gate-sounding pairs edited across how many datasets, counting edits loaded from save points
- Save is enabled only when an edit changed since it loaded, or was made from scratch
- Reads/writes edit state via `ProcessContext`'s `inMemoryDiffs`, `inMemoryDiffDirty`, `inUseAction`, `selectionShape`, `selectionBandWidth`, `undoLastEdit`, `saveAllDiffs`
- A Shift-click in a `PlotView` never moves the current sounding: every shape ends in a Shift press and release, and polygon and ellipse points are Shift-clicks.

**Implementation:** See `frontend/src/widgets/InUseEditor.jsx`.

### PluginManager

Table of installed frontend/backend plugins with enable/disable/upgrade controls.

**Features:**
- Lists plugins (bundled or remote) with latest version, enabled state, and whether an upgrade is available
- Enable/disable/upgrade actions via `useEnablePlugin`/`useDisablePlugin`/`useUpgradePlugin` mutations
- Points users at the `build_frontend_plugin` process type for adding new plugins
- Changes take effect after a page reload

**Implementation:** See `frontend/src/widgets/PluginManager.jsx`.

### PlotView

GPU/WebGL scientific plotting built on the `gladly-plot` npm package, with a pluggable layer-type registry. There is no Plotly involved anywhere in this pipeline.

**Architecture:**
- A `gladly-plot` `Plot` instance (from `frontend/src/widgets/PlotView/index.jsx`) owns a `<canvas>`-backed regl/WebGL2 context and renders a config-driven set of layers
- **Layer Type Registry**: Pluggable layer types register themselves with `registerLayerType(name, new LayerType({...}))` at module load time (side-effect imports)
- **Config-driven layers**: The pane's `layoutConfig` (`{ transforms, layers, axes }`) is handed to `plot.update({ data, config })`; each entry in `layers` names a registered layer type plus its parameters
- **Dataset Integration**: `ProcessContext`'s `datasetCollection` is converted to a `DataGroup` (`dc.toDataGroup()`) for gladly's built-in resolution; custom layer types instead read raw dataset objects directly off `plot._rawData` (see the `gladly 0.0.6 DataGroup/_children Pattern` notes in project memory for why)
- **Pinned datasets**: a layer parameter `<processName>.<version>.<datasetName>[.<part>][.<column>]` pins an output of another process version beside the `current.*` ones, which are the active process's data for the part selected in the top bar. A part's name is its line's name, so by default a pinned path follows the selected line: it shows the pinned dataset's part with the same name as the selected part, and with `all` selected it shows every part. If the pinned dataset has no part of that name, the pane draws nothing for that dataset and says so in a banner. A path can instead name a fixed part, e.g. `averaged.2.processed_data.1070` (or `averaged.2.processed_data.1070.Line` for a column of it), which stays put whatever is selected. A fourth segment counts as a part only when the dataset has a part of that name; otherwise it is a column of the followed part. Part names in paths are encoded like process and dataset names (a `.` becomes `,`). See `frontend/src/widgets/PlotView/pinnedDatasets.js`
- **Selected sounding in pinned datasets**: the selected sounding is a row of the current dataset. Layers that mark or plot it (SoundingMarker, SoundingPlot, SoundingResistivityPlot, the ResistivityCurtain marker) find the matching row of a pinned dataset by line and `gtime`: the same line, nearest `gtime`. Row numbers do not carry over, because averaging and culling change the rows, and `gtime` alone is not enough, because it is seconds of day and repeats on lines flown on different days. A click in a pinned pane is matched back the same way. With no matching row (another line, or no line or `gtime` column) the marker is not drawn. See `frontend/src/widgets/PlotView/soundingMatch.js`
- **Picking & interaction**: `plot.on('mousemove'|'click', handler)` and `plot.pick(x, y)` drive the status bar and sounding-selection logic in `PlotView`
- **Axis menu**: gladly's built-in right-click menu (show/hide each axis and, separately, its tick labels and title; lock an axis range; reset the view) is on by default (its `axis_menu`/`plot_menu` config gates default `true`, so PlotView leaves them unset). PlotView only (a) injects one app-specific row — the **Status bar** toggle — through gladly's `'contextmenu_open'` hook, and (b) persists the menu's changes back into the layout node. A menu change does **not** alter the React `config` prop, so the normal update-effect write-back never re-runs for it; instead `PlotView` keeps a `saveConfigRef` that force-writes `plot.getConfig()` (plus its own `statusBar` field) back via `parentUpdate`, and wires it to gladly's change events:
  - `'axisoptions'` with any key **other than** `locked` (`visible`/`tickLabelsVisible`/`titleVisible`, and the 0.0.22 `scale`/`colorscale`/`colorbar`/`filterbar`/2D-pair keys) → a per-plot write-back (`saveConfigRef.current()`). The handler never assumes `event.axis` is a slot (a 2D colour-pair change carries `axis: null` + `axis2d`).
  - `'axisoptions'` with `key === 'locked'`, and `'axislimit'` (a typed limit) → `saveAllPlots()` on `PlotGroupContext`, because the pinned/typed range is shared across every linked plot, not just the one acted on. gladly's lock is **local to one plot** (it does not propagate across links), so Ymerflow does not re-lock the others — it only persists each plot's shared range.
  - **Reset** fires no gladly event, so the `'contextmenu_open'` handler attaches a listener to the menu's own Reset button that calls `saveAllPlots()` on the next microtask (after gladly's linked-axis domain changes settle).
  `PlotGroupContext.saveAllPlots()` iterates a per-plot saver map (each `PlotView` registers its `saveConfigRef` via `addPlot(id, plot, save)`) so one call persists the whole linked workspace.
  - **Gates**: for each gate layer (`ChannelPlot`, `GateAnomalyPlot`, `SoundingPlot`) the same hook appends a grid of gate checkboxes (`frontend/src/widgets/PlotView/gateMenu.js`). A change calls `PlotGroupContext.planHiddenGatesAll(channel, list)`, which asks every open PlotView's `planHiddenGatesRef` (registered as the fourth argument of `addPlot`) for its config with the list set on its gate layers of that channel, starting from `plot.getConfig()` so pan and zoom are kept. The menu then writes all of them in one layout update (`withLayoutConfigs()` and `LayoutContext.updateLayout`). One update, not a `parentUpdate` per pane: flexout rebuilds a parent node from what it last rendered, so a second write in the same tick undoes the first. "GEX default" passes no list, which removes `hidden_gates` from those layers. See [Hidden gates](#hidden-gates).
- **Axis titles across a change of quantity kind**: gladly stores each axis's quantity kind in its config (`axes.<slot>.quantity_kind`, written by `getConfig()`) and drops the whole entry, typed `label` included, when the layers give that axis another kind on the next build. A pane built before its data arrives gets fallback kinds (FlightlinePlot falls back to the map kinds), so the build with the data used to drop its typed titles, which then showed as dataset paths. Before every rebuild, `keepTypedAxisTitles()` (`frontend/src/widgets/PlotView/axisKinds.js`) resolves each axis's kind from the layers and, where the stored one differs, keeps only the typed title and the visibility toggles, dropping the rest as gladly would.
- **Quantity kinds of data columns**: `datamodel/dataset.js` maps known XYZ columns to quantity kinds (`XYZ_STATIC_QK`), among them `TxAltitude`/`tx_altitude`/`tx_alt` to `tx_altitude_m` ("Tx altitude above ground (m)") and `PLNI`/`PowerLineMonitor` to `power_line_noise`. `alt`/`Alt` stay `altitude_m`, since some deliveries hold the system's elevation in them. `toDataGroup()` gives every other column its bare name as quantity kind, so a title reads `Height`, not `current.processed_data.Height`, and the same column of two datasets shares an axis.
- **Status bar**: each PlotView draws its own readout bar only when `layoutConfig.statusBar` is `true` (off by default). Regardless of that flag, it `publishReadout({ coords })` on mousemove and `publishReadout({ pick })` on click to the shared readout store on `PlotGroupContext`; the one **workspace status bar** (`frontend/src/PlotStatusBar.jsx`, rendered under `<MainLayout />` in `App.jsx`) subscribes and shows the readout for the plot under the pointer. The store is deliberately not React state — see `frontend/src/plotReadoutStore.js` (`plotReadoutStore.test.js`) — so the many-per-second updates write `textContent` directly instead of re-rendering

**Layer Type Structure:**

Layer types are defined in `frontend/src/widgets/PlotView/elements/` and registered with `gladly-plot`'s `registerLayerType`. Each one supplies:
- `getAxisConfig(parameters)` - returns `{ xAxis, xAxisQuantityKind, yAxis, yAxisQuantityKind }` for axis assignment
- `vert` / `frag` - GLSL (`#version 300 es`) vertex and fragment shader source strings
- `schema(data)` - JSON Schema for the layer's own configurable parameters
- `createLayer(regl, parameters, data, plot)` - builds the actual attribute arrays (`Float32Array`s) and returns one or more `{ attributes, uniforms, primitive }` draw calls

For example, `frontend/src/widgets/PlotView/elements/FlightlinePlot.js` registers a `FlightlinePlot` layer type that plots `lon`/`lat` (or configurable) columns as points/lines, colored by a single RGB uniform-per-vertex:

```javascript
import { LayerType, registerLayerType, AXIS_GEOMETRY } from 'gladly-plot';

registerLayerType('FlightlinePlot', new LayerType({
  name: 'FlightlinePlot',

  getAxisConfig: (parameters) => ({
    xAxis: parameters.xAxis ?? 'xaxis_bottom',
    xAxisQuantityKind: 'epsg_4326_x',
    yAxis: parameters.yAxis ?? 'yaxis_left',
    yAxisQuantityKind: 'epsg_4326_y',
  }),

  vert: RGB_VERT,   // GLSL vertex shader
  frag: RGB_FRAG,   // GLSL fragment shader

  schema: (data) => ({
    type: 'object',
    properties: {
      dataset:  { type: 'string', 'x-format': 'datasetPath' },
      x_column: { type: 'string', default: 'lon' },
      y_column: { type: 'string', default: 'lat' },
      mode:     { type: 'string', enum: ['lines', 'markers', 'lines+markers'], default: 'markers' },
      color:    { type: 'string', default: 'blue' },
      xAxis:    { type: 'string', enum: X_AXES, default: 'xaxis_bottom' },
      yAxis:    { type: 'string', enum: Y_AXES, default: 'yaxis_left'   },
    },
    required: ['dataset'],
  }),

  createLayer: function(regl, parameters, data, plot) {
    const rawData     = plot?._rawData ?? data;
    const dataset      = resolveDataPath(rawData, parameters.dataset);
    const flightlines  = dataset?.flightlines;
    if (!flightlines) return [];
    // ... build Float32Array attributes from flightlines[x_column]/[y_column] ...
    return [{ attributes: attribs, uniforms: { pointSize: 3.0 }, primitive: 'points' }];
  },
}));
```

**See:** `frontend/src/widgets/PlotView/elements/index.js` for the registry of all layer types, and `frontend/src/widgets/PlotView/index.jsx` for how the `Plot` instance is created and driven.

**Widget-level `get_schema`/`get_default` vs. per-layer-type `schema`:**

These are two unrelated conventions that happen to share the word "schema" — don't conflate them:

- **Widget-level `get_schema(data_context)` / `get_default(data_context)`** is a generic convention any widget component can opt into (as static functions on the component, like `title`). `Pane.jsx` and `TabSet.jsx` check `Widget.get_schema` — if present, a "Configure" (gear icon) action appears in the pane menu that opens a modal rendering a JSON Schema form (`CustomForm`) built from `Widget.get_schema(data_context)`, pre-filled from `Widget.get_default(data_context)` merged with the node's current data. Submitting the form calls `parentUpdate('replace', node.id, formData)`. Among the app widgets, only `PlotView` currently defines `get_schema`/`get_default`; the flexout container builtin `Grid` also defines them (for its `rows`/`cols`).

  `data_context` is threaded from `ProcessContext` down through `App.jsx` → `LayoutProvider` (`<LayoutProvider ... data_context={processContext}>`) → `LayoutContext`, and `Pane`/`TabSet` read it via `useContext(LayoutContext)`. So it really does carry the full `ProcessContext` value — but `PlotView.get_schema` itself does **not** walk `data_context.processes`/`versions`/`outputs` to build a dataset-name enum. It calls into `gladly-plot` directly:

  ```javascript
  PlotView.get_schema = (data_context = {}) => {
    // Pass null data so gladly emits x-format:'expression' schemas (no column enums);
    // combobox widgets populate options from ProcessContext at runtime.
    const rawGladlySchema = Plot.schema(null, data_context.layoutConfig);
    // ...wraps/patches rawGladlySchema for rjsf compatibility...
    // statusBar is PlotView's own layoutConfig field (not gladly's), injected here:
    gladlySchemaRest.properties.statusBar = { type: 'boolean', title: 'Status bar', default: false };
    return {
      type: 'object',
      properties: {
        id:           { type: 'string', title: 'ID',          readOnly: true },
        widget:       { type: 'string', title: 'Widget Type', readOnly: true },
        layoutConfig: gladlySchemaRest,
      },
      required: ['layoutConfig'],
    };
  };

  PlotView.get_default = () => ({
    layoutConfig: { transforms: [], layers: [], axes: {}, statusBar: false },
  });
  ```

  `statusBar` is PlotView's own field, so it is preserved across the `plot.getConfig()` write-back (gladly would otherwise drop the unknown key). Its `get_schema()` output also feeds the workspace-schema export (see below).

**Workspace-layout schema export (frontend-owned):**

The frontend owns the whole workspace-layout JSON Schema and builds it in one place: `frontend/src/flexout/workspaceSchema.js`. `buildWorkspaceSchema(appWidgets)` declares the generic node envelope (`id`, `widget`, `customTitle`, `compact`, `additionalProperties: false`), merges the flexout builtins (`VerticalSplit`, `HorizontalSplit`, `TabSet`, `Grid`, `Empty` — imported from `LayoutContext.jsx`) with the app's leaf widgets, and emits one `<Widget>Node` def per widget under a recursive `Node = oneOf[...]`. For the container widgets it injects `children` (recursing to `#/$defs/Node`), `globalCompact`, and each container's structural fields (`size` / `activeTab` / `colWidths` / `rowHeights`). Each widget's `get_schema()` is merged in: a schema with a `layoutConfig` property nests under `layoutConfig` (PlotView), a bare schema's properties become top-level node fields (Grid's `rows`/`cols`). A widget's own `$defs` ride along on its node def.

`App.jsx` exposes `window.__ymerflow_workspace_schema = buildWorkspaceSchema(widgets)` alongside `window.__ymerflow_widgets`. `npm run export-schemas` (`frontend/scripts/export-widget-schemas.mjs`) drives the running dev server with puppeteer, reads that object, and dumps it verbatim to `backend/widget_schemas.json` (filename kept for path stability, though it now holds the full recursive schema document rather than a per-widget map). The backend MCP tools only slice this document — they never construct schema. Regenerate it whenever a widget's `get_schema()` or the node envelope changes. See `docs/plans/done/frontend-owned-workspace-schema.md`.

- **Per-layer-type `schema(data)`** (see `FlightlinePlot.js` above) is a separate, unrelated convention internal to `gladly-plot`'s `LayerType` — it describes that one layer type's own parameters (e.g. `dataset`, `x_column`, `color`) and has nothing to do with `ProcessContext` or `data_context`.

**Adding a Layer Type:**

1. Create a new file in `frontend/src/widgets/PlotView/elements/`
2. Call `registerLayerType(name, new LayerType({ getAxisConfig, vert, frag, schema, createLayer }))`
3. Import it as a side effect in `frontend/src/widgets/PlotView/elements/index.js`

**See existing examples:**
- `frontend/src/widgets/PlotView/elements/ChannelPlot.js`
- `frontend/src/widgets/PlotView/elements/FlightlinePlot.js`
- `frontend/src/widgets/PlotView/elements/ResistivityCurtain.js`

#### In-use editing layers

Two layer types edit a dataset's in-use flags with the InUse Editor: `ChannelPlot`, the gate profiles along the line, and `GateAnomalyPlot`, a gate-by-distance section. With `inUseMode: true`, a Shift+drag lasso in either one applies the InUse Editor's current action (Enable / Disable / Clear) to the selected soundings and gates.

`GateAnomalyPlot` draws one channel of one dataset as cells: x is `xdist`, the same axis as ChannelPlot, so stacked panes line up; y is the gate key, as in the GEX (gate 0 is the first gate), early gates at the top. Each cell is colored by `log10(value) − log10(running median)`, where the running median is taken over that gate's in-use values within ±`window_m` meters along the line. The scale is brown below the median, white at it, and green above, clipped at ±`range_decades`. Coupling, fences and IP then show as columns and bands against the decay. Cells not in use are grey, as are cells with no value: a non-positive value, or a window where fewer than a quarter of the soundings are in use. Pending edits are drawn as tints: red for manually disabled and blue for manually enabled. The median is recomputed when the dataset, the window or the in-use mask changes, not on every edit. See `frontend/src/widgets/PlotView/gateAnomaly.js`.

| Parameter | Default | |
|---|---|---|
| `dataset`, `channel` | `Ch01` | the dataset path and channel, as for ChannelPlot |
| `inUseMode` | `false` | draw pending edits and edit with the lasso |
| `selection` | `inuse_brush` | injected by PlotView when `inUseMode` is on |
| `window_m` | `500` | running median half-width along the line [m] |
| `range_decades` | `0.5` | color range, ±0.5 decades = ×0.3 to ×3 the median |
| `bad_color` | grey | color of cells not in use or without a value |
| `altitude_correction` | `false` | remove the part of each gate's anomaly that transmitter-height changes explain |
| `altitude_column` | `""` | transmitter height above ground [m]; empty means the first of `tx_altitude`, `alt`, `TxAltitude`, `tx_alt` in any case, as libaarhusxyz finds it |
| `hidden_gates` | absent | gates to hide, see [Hidden gates](#hidden-gates) |

The running median absorbs height changes slower than the window, but a fast climb, over a powerline for instance, lowers the early gates and shows as a column. With `altitude_correction` on, each gate's anomaly is fitted, per line and by least squares on in-use cells, against the height anomaly: the height minus its running median, in meters. The fitted term is then removed. The slope is in decades per meter and should be negative and largest at the early gates. Height enters the response only through a factor e^(−2λh), so to first order log amplitude is linear in height; the derivation is in `docs/plans/done/gate-anomaly-altitude.md`. Cells without a height are grey, and if no height column is found the layer draws nothing and logs an error. Pilots often climb over powerlines, so coupled cells that are still in use can bias the slope and the correction can partly hide real coupling: compare a corrected pane with an uncorrected one.

Both layers write to one in-memory store in `ProcessContext` (`inMemoryDiffs`, see `frontend/src/datamodel/inUseDiffs.js`). Edits are keyed by dataset path, channel, gate and global sounding index, the part-local index mapped through `flightlines.apply_idx`. So an edit made in one pane is drawn in the other before saving, and Save writes one diff for the dataset. Both panes must use the same dataset path for this to happen. The lasso mapping and the lookup of pending edits are shared in `frontend/src/widgets/PlotView/inUseEdits.js`.

Put each editing layer in its own pane. The layers in one pane share its selection channel, and a lasso mask only fits the layer type that drew it, so PlotView logs an error and skips a layer whose mask does not fit. A layout with the profiles above the section, sharing the x axis, and the InUse Editor beside them:

```javascript
{
  id: "cull", widget: "VerticalSplit", size: 0.85,
  children: [
    { id: "cull-plots", widget: "HorizontalSplit", size: 0.5,
      children: [
        { id: "profiles", widget: "PlotView", layoutConfig: {
            layers: [{ ChannelPlot: { dataset: "current.processed_data", channel: "Ch01", inUseMode: true } }],
            // ChannelPlot gives gladly no distance range, so set it here; its |dB/dt| range
            // follows the in-use values of the shown gates when yaxis_left has none saved.
            axes: { xaxis_bottom: { min: 0, max: 50000 }, yaxis_left: { scale: "log" } } } },
        { id: "section", widget: "PlotView", layoutConfig: {
            layers: [{ GateAnomalyPlot: { dataset: "current.processed_data", channel: "Ch01", inUseMode: true } }] } },
      ] },
    { id: "editor", widget: "InUseEditor" },
  ],
}
```

PlotViews in one workspace link axes of the same quantity kind, so zooming along `xdist` in one pane moves the other. The section's y axis comes out reversed so that early gates are at the top; to set its range by hand, give `min` the late gate and `max` the early one.

`ChannelPlot` reports its `|dB/dt|` range over the in-use values it draws, pending edits included, so grey gates and dips never stretch it (over every drawn value when none is in use). A range saved in the axis config still wins until a reset. Its pick readout, and `GateAnomalyPlot`'s, names the picked gate by gate key.

#### Hidden gates

`ChannelPlot`, `GateAnomalyPlot` and `SoundingPlot` take `hidden_gates`, a gate list such as `"0-2, 7"` of gate keys, the same index as in the GEX (gate 0 is the first gate). Hiding is view-only. With no `hidden_gates` a layer hides the gates its dataset's GEX turns off: gate keys 0 to `RemoveInitialGates` - 1 of its channel (`dataset.system.Channel<n>.RemoveInitialGates`, counted from the same origin as `NoGates`), worked out on every build and never written into the workspace. A dataset without a GEX, or a channel without `RemoveInitialGates`, hides nothing, and so does an empty list. The parser, the GEX default and the helpers live in `frontend/src/widgets/PlotView/hiddenGates.js`.

- `ChannelPlot` keeps a tile per gate, so the tile-to-gate mapping of the edit path holds, and gives a hidden gate's vertices `NaN`: neither drawn nor selected.
- `GateAnomalyPlot` keeps every cell in its layout, so `cellEditEntries()` still maps a mask back, gives a hidden gate's cells `gate = NaN`, which its shader drops, and narrows its gate axis to the shown gates.
- `SoundingPlot` gives a hidden gate a gate time of -1 s, which its shader drops in the ensemble and the current sounding alike.

The right-click menu's gate grid writes the list into every gate layer of the same channel in the workspace (see the **Gates** item above), so the panes of one moment stay linked. A list typed in one pane's Configure form stays that pane's own until the next change in the menu.

#### Saving edits

Edits are saved on the process version that made the edited dataset, as a new version of that process that replays them. Where they go depends on the dataset:

- A pipeline's save point. A `process_tem` (emerald) or `yf_process_tem` (ymerflow) pipeline can carry `save_intermediate_and_apply_diff` steps. Each one writes the data as the steps above it left it, under its `name`, and replays one edit, its `diff` URL, against that state. When an editing layer plots a save point's output, PlotView calls `ensureSavePointEditLoaded` with the layer's dataset path, and the step's `diff` is loaded into the in-memory edit for that path. The output is the state before the edit and the edit is drawn on top of it, so the plot shows the edited data and the person changes the edit in place. Save replaces the step's `diff` with the whole edited state, or sets it to `null` if the person emptied it. The step is matched by its args, a `name` equal to the dataset name and a `diff` field, never by its key, which differs between the two libraries.
- A process-level `diff` list (`apply_manual_edits`). Each Save appends one URL, holding only that round's edits.

Any other output cannot be edited: Save refuses it before uploading, since the re-run would drop the edits. That includes a pipeline's bare final output, which is the state after its edits; a pipeline keeps its final output editable by ending with a save point.

Save writes only edits that changed since they loaded (or were made from scratch): a save point that was opened but not edited is not uploaded again, and its step keeps its `diff` URL. All changed datasets of one process version go into one new version, so editing two save points of a pipeline and saving re-runs it once with both steps' `diff`s replaced. A save point whose saved edit is still loading, or failed to load, cannot be saved, since the save would replace the saved edit with only the new one. The helpers are `saveIntermediateStep`, `diffFromColumns` and `editedParameters` in `frontend/src/datamodel/inUseDiffs.js`; the loop is `saveAllDiffs` in `frontend/src/ProcessContext.jsx`.

## Widget State Management

### Using ProcessContext

Most widgets need access to process data:

```javascript
import { useContext } from 'react';
import { ProcessContext } from '../ProcessContext';

function MyWidget() {
  const {
    processes,          // Array of all processes
    activeProcess,      // { processId, version } or null
    setActiveProcess,   // Function to set active process
  } = useContext(ProcessContext);

  // Access full process data
  const process = processes.find(p => p.id === activeProcess?.processId);
  const version = process?.versions[activeProcess?.version];

  return (
    <div>
      {version && (
        <>
          <h4>{process.name}</h4>
          <p>State: {version.state}</p>
          <p>Outputs: {JSON.stringify(version.outputs)}</p>
        </>
      )}
    </div>
  );
}
```

### Process Object Structure

```javascript
{
  id: "process-abc-123",
  name: "FFT Analysis",
  type: "fft",
  versions: [
    {
      version: 0,
      parameters: { /* JSON Schema params */ },
      outputs: {
        "spectrum": "http://localhost:8000/dataset/xyz-789"
      },
      state: "completed",  // "pending" | "running" | "completed" | "failed"
      logs: [
        { timestamp: "2024-01-01T12:00:00Z", message: "Starting..." },
        // ...
      ]
    }
  ]
}
```

### Local Widget State

Widgets can maintain their own local state:

```javascript
function MyWidget() {
  const [selectedItem, setSelectedItem] = useState(null);
  const [filters, setFilters] = useState({ showAll: true });

  // Widget state persists while widget is mounted
  // State is lost when widget is removed from layout
}
```

### Persistent Widget Configuration

For configuration that should persist across sessions (survive save/reload of the workspace), store it directly as extra fields on the layout node itself. `Pane.jsx` renders `<Widget parentUpdate={parentUpdate} {...node} />` — every field on the node object is spread in as a prop, and `parentUpdate` is how the widget writes changes back into the layout tree. `PlotView` is the built-in example of this: it keeps its per-pane config under a `layoutConfig` field on the node.

```javascript
// A layout node is a plain object; any extra fields become widget props
{
  id: "pane-123",
  widget: "PlotView",
  layoutConfig: {
    layers: [ { FlightlinePlot: { dataset: "..." } } ],
    axes: {},
  }
}

// Access in the widget:
function PlotView({ id, widget, layoutConfig, parentUpdate, ...rest }) {
  const updateConfig = (newConfig) => {
    parentUpdate('replace', id, { id, widget, layoutConfig: newConfig, ...rest });
  };
  // ...
}
```

Widgets that want a "Configure" (gear icon) action in the pane menu instead of (or in addition to) editing their own state directly can define static `get_schema(data_context)` / `get_default(data_context)` on the component — see the PlotView section above for the real convention `Pane.jsx`/`TabSet.jsx` use to drive that modal.

## Widget Communication

### Via Active Process

The primary communication mechanism is through the active process:

```javascript
import { useContext } from 'react';
import { ProcessContext } from '../ProcessContext';
import { useCreateProcess } from '../datamodel/useQueries';

// ProcessEditor: User creates/edits process
const { setActiveProcess, invalidateProject } = useContext(ProcessContext);
const createProcess = useCreateProcess();
const newProcess = await createProcess.mutateAsync({ proc, projectId });
await invalidateProject(projectId);
setActiveProcess({ processId: newProcess.id, version: 1 });

// FlowView: Shows visual feedback
const { activeProcess } = useContext(ProcessContext);
// Highlights active process node

// PlotView: Displays active process outputs
const { processes, activeProcess } = useContext(ProcessContext);
const outputs = processes.find(p => p.id === activeProcess.processId)
  ?.versions[activeProcess.version]?.outputs;
```

### Via Custom Context

For widget-specific communication that doesn't belong in `ProcessContext`, create a custom context and provide it alongside the other app-level providers in `App.jsx`. `PlotGroupContext` (`frontend/src/PlotGroupContext.jsx`) is the real built-in example — it lets multiple `PlotView` instances share a `gladly-plot` `PlotGroup` so their pan/zoom stay linked:

```javascript
// PlotGroupContext.jsx
import React, { createContext, useEffect, useRef } from 'react';
import { PlotGroup } from 'gladly-plot';

export const PlotGroupContext = createContext(null);

export function PlotGroupProvider({ children }) {
  const groupRef = useRef(null);
  if (!groupRef.current) {
    groupRef.current = new PlotGroup({}, { autoLink: true });
  }
  useEffect(() => () => { groupRef.current?.destroy(); groupRef.current = null; }, []);

  const value = {
    addPlot:    (name, plot) => groupRef.current?.add(name, plot),
    removePlot: (name)       => groupRef.current?.remove(name),
  };
  return <PlotGroupContext.Provider value={value}>{children}</PlotGroupContext.Provider>;
}

// Used inside PlotView:
const { addPlot, removePlot } = useContext(PlotGroupContext);
```

## Best Practices

### Data Access

**✅ DO**: Access process data directly from the processes array

```javascript
const process = processes.find(p => p.id === activeProcess.processId);
const outputs = process?.versions[activeProcess.version]?.outputs;
```

**❌ DON'T**: Assume data exists in complex abstractions

```javascript
// Don't create unnecessary intermediate state
const [currentOutputs, setCurrentOutputs] = useState({});
```

### Performance

**✅ DO**: Memoize expensive computations

```javascript
const processedData = useMemo(() => {
  return heavyComputation(rawData);
}, [rawData]);
```

**❌ DON'T**: Fetch data in render

```javascript
// Don't do this - causes infinite re-renders
const MyWidget = () => {
  const data = fetch(url).then(r => r.json());  // ❌ Wrong!
  return <div>{data}</div>;
};
```

### Error Handling

**✅ DO**: Handle loading and error states

```javascript
function MyWidget() {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    fetch(url)
      .then(r => r.json())
      .then(setData)
      .catch(setError)
      .finally(() => setLoading(false));
  }, [url]);

  if (loading) return <div>Loading...</div>;
  if (error) return <div>Error: {error.message}</div>;
  return <div>{/* render data */}</div>;
}
```

### Styling

**✅ DO**: Use inline styles or CSS modules for widget-specific styling

```javascript
// Inline styles for simple cases
<div style={{ padding: '10px', backgroundColor: '#f0f0f0' }}>

// CSS modules for complex styling
import styles from './MyWidget.module.css';
<div className={styles.container}>
```

**❌ DON'T**: Use global CSS that might conflict

```css
/* ❌ Too generic, might conflict */
.container { padding: 10px; }

/* ✅ Widget-specific */
.myWidget-container { padding: 10px; }
```

## Advanced Topics

### Widget Props

`Pane.jsx` renders each widget as `<Widget parentUpdate={parentUpdate} {...node} />` — so a widget receives `parentUpdate` plus every field on its layout node spread in directly (at minimum `id` and `widget`, plus whatever custom fields the widget itself stores there, e.g. PlotView's `layoutConfig`). There is no `onClose`/`onPopout` — popout-to-new-window is not implemented anywhere in the current codebase, and pane removal goes through `parentUpdate('remove', id)` instead of a dedicated callback prop.

```javascript
function MyWidget({ id, widget, parentUpdate, ...rest }) {
  // id: unique identifier for this pane's layout node
  // widget: this widget's registered name (e.g. "MyWidget")
  // parentUpdate(action, id, newNode): 'replace' this node's data, or 'remove' it
  // ...rest: any custom fields this widget has stored on its own node

  return (
    <div>
      <button onClick={() => parentUpdate('remove', id)}>Close Me</button>
    </div>
  );
}
```

### Widget Lifecycle

```javascript
function MyWidget() {
  // Runs on mount
  useEffect(() => {
    console.log('Widget mounted');

    // Cleanup on unmount
    return () => {
      console.log('Widget unmounted');
    };
  }, []);

  // Runs when dependencies change
  useEffect(() => {
    console.log('Active process changed');
  }, [activeProcess]);
}
```

### Multiple Instances

Widgets can be instantiated multiple times — each occurrence is a separate layout node with its own `id`, rendered by its own `Pane`:

```javascript
// Two PlotView leaf nodes in the layout tree, each with its own config
{ id: "plot-1", widget: "PlotView", layoutConfig: { /* ... */ } }
{ id: "plot-2", widget: "PlotView", layoutConfig: { /* ... */ } }
```

Since `id` and any custom fields are spread in as props (see Widget Props above), each instance naturally receives its own data:

```javascript
function PlotView({ id, layoutConfig, parentUpdate }) {
  // layoutConfig is this instance's own config, already scoped by the layout tree
  // ...
}
```

## Plugin render hooks

Beyond `widgets`, the host exposes named render hooks that plugins fill via `registerHook(...)`.
One worth documenting explicitly is the Process Editor's cost display.

### `resource_cost_display`

`ProcessEditor.jsx` resolves the first registered provider and renders its `Component` in two
places — the always-visible card footer and the resource-configuration modal — passing:

```jsx
<CostDisplay
  cpuCores={number}
  memoryGb={number}
  deadlineMinutes={number}
  accountData={user}                 // AuthContext.user (carries current_plan/usage/balance); may be null
  variant={"summary" | "detailed"}   // "summary" in the footer, "detailed" in the modal
/>
```

`accountData` and `variant` are **optional and additive** — a provider that ignores them still
works. The host does not interpret `current_plan`/`usage`/`balance`; it merely forwards them (a
billing plugin populates them server-side). `variant` only says *where* the component is rendering;
the plugin decides what each level contains.
