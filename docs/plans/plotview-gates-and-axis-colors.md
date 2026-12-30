# PlotView: hidden gates, in-use state in the sounding plot, axes in their curve's color, a range per moment, and depth in the 1D model plot

**State:** every question decided 2026-12-02; part B revised 2026-12-03 for the cloud of all soundings (B1a)
**Labels:** enhancement, frontend, gladly
**Tracking:** Part of YmerFlow/ymerflow-business#191 (hidden gates), YmerFlow/ymerflow-business#192 (sounding plot in-use state and editing), YmerFlow/ymerflow-business#193 (axis colors and titles), YmerFlow/ymerflow-business#194 (a range per moment), YmerFlow/ymerflow-business#200 (depth in the 1D model plot)

## Motivation

Five wishes from editing dual-moment time-domain data, one part each:

- **A. Hide chosen gates from a profile plot.** The low moment's early gates are not in use, drawn grey, and sit two decades above the gates that are. Where the signal changes sign the absolute value dips toward zero, and those dips cross the plot. Together they set the vertical range and bury the gates that matter. Hiding them is view-only: the data and its in-use flags stay as they are.
- **B. Show and edit the in-use state in the sounding plot.** The sounding (decay-curve) plot draws every gate of the current sounding in one color, so a not-in-use early gate, or a sign-change dip inside the turn-off, looks like data. The decay curve is also where a bad gate is easiest to see, and today it cannot be culled there.
- **C. Color each y-axis like its curve, and title it readably.** A pane with two y-axes, altitude above ground on the left and power-line noise on the right, draws its curves in two colors and both axes black, so nothing says which axis belongs to which curve. Both titles are raw dataset paths cut off at the pane edge.
- **D. Give each moment its own |dB/dt| range.** The low-moment and high-moment profiles share one vertical range, because every axis of the same quantity kind is linked across the workspace. The high moment needs about 1e-3 to 1e4, so the low moment, which sits within 10 to 1e4, is squeezed into the top of its pane and cannot be zoomed on its own. The distance axis and the current sounding should stay shared.
- **E. Plot the 1D model against depth.** The 1D model plot draws resistivity against elevation. The wish is depth below ground on the vertical axis, increasing downward.

Parts A, B and E are Ymerflow work. Parts C and D are mostly gladly (`redhog/gladly`, published as `gladly-plot`), with a little Ymerflow wiring.

## What exists

Read against Ymerflow master at 906a005 (2026-11-30, which needs `gladly-plot` ^0.0.31).

### Profile and sounding layers

- `ChannelPlot` draws a gate profile: one tile per gate, each a list of segments between neighboring soundings, colored by gate through a colorscale. With `inUseMode` on it draws four in-use states (`inUseEdits.js`): in use (gate color), enabled by hand (green), not in use (grey, `bad_color`), disabled by hand (red). A segment takes the worse state of its two ends. It reports no range for its y quantity (`dbdt_abs_pT`), which is why gladly logs "has no domain for quantity kind 'dbdt_abs_pT'".
- `GateAnomalyPlot` draws a gate-by-distance section, one cell per gate and sounding, gates numbered from 1 on its y axis (gate key plus one).
- `SoundingPlot` draws |dB/dt| against gate time in three sublayers: every sounding of the part as a translucent ensemble, filtered by distance along line, then the current sounding's segments and its dots on top in one color (`color`, default black). Every sounding is uploaded once as an nD column, and the current one is read through a uniform, so a click moves the curve without a rebuild. Its ranges are a fixed starting window (gate time 1e-7 to 1e-1 s, |dB/dt| 1e-12 to 1e-6), not a scan of the data (`done/sounding-ensemble-gpu-columns.md`).
- Gladly's auto-range collects the `domains` each layer reports. Ymerflow's `PlotGroupContext` puts every PlotView in one `PlotGroup` with `autoLink: true`, so every axis with the same quantity kind is linked across the workspace: the profile's |dB/dt| axis and the sounding plot's are one range, and a link mirrors whichever plot set it last. A range set by zoom or typed in is written into the axis config and saved with the workspace, and it wins over the auto-range until a reset. Workspaces built from templates often save one on every gate pane.

### In-use editing

- `PlotView` registers editing layers under the `inuse_brush` selection channel. A finished shape gives one 0/1 mask per tile; `PlotView` maps it to edit entries (`segmentEditEntries` for the profile, `cellEditEntries` for the anomaly section), each keyed by dataset path, channel, gate key and global sounding index, and passes them to `applyInMemoryEdit`. The InUse editor's undo and Save work on those entries, and both editing layers draw pending edits from `_inMemoryDiffs`.
- The InUse editor passes the shape and the band width to every plot (`setLassoMode`). The band width is in meters, the units of the profile's distance axis.
- A layer type can return several sublayers, and since `gladly-plot` 0.0.30 a sublayer may set its own `selection`, `'none'` to stay out of a selection. The current-sounding marker of `ChannelPlot` and `GateAnomalyPlot` is such a sublayer (`done/fix-inuse-editing-marker-sublayer.md`). Between the fast path (2026-11-25) and that fix (2026-11-30) the marker was counted in the selection, and every edit in those layers was refused.

### Axes and titles

- Gladly draws an axis line and its ticks black, or red while the axis is locked (`Axis.render`). Tick labels and the title are drawn from a glyph atlas rendered in black (`TickLabelAtlas`), sampled as is (`MasterCanvas`).
- A title is `axes.<id>.label` when set, else the label registered for the axis's quantity kind. A column with no quantity kind takes its own expression as one, so the title is the full path, for example `current.processed_data.TxAltitude`.
- Ymerflow maps known XYZ columns to quantity kinds in `datamodel/dataset.js` (`XYZ_STATIC_QK`: distance, line, coordinates, elevation, `alt`/`Alt` and a few altitude columns). `DatasetCollectionAdapter.getQuantityKind` falls back to the bare column name for anything else, but `toDataGroup()`, which `PlotView` uses, passes only the mapped columns, so `TxAltitude`, `Height`, `PLNI` and `PowerLineMonitor` arrive with none.
- Gladly's built-in `lines` and `points` layers draw black unless they have a color axis (`vData`, through a colorscale). Neither has a plain color option. Ymerflow's own `FlightlinePlot` does (`color`, a CSS color), and it is what a two-axis profile pane of flight data uses: one `FlightlinePlot` per column, each with its color and its y axis.
- As seen in such a pane, not yet explained: its saved config has typed titles on both y axes (`axes.yaxis_left.label` and `axes.yaxis_right.label`), yet the pane showed the dataset paths. Gladly reads `label` by axis slot and PlotView passes the axes through unchanged, so something drops typed labels for this layer. To be found in the browser.

### Linking and the 1D model plot

- `PlotGroup._updateAutoLinks` links every pair of axes, spatial, color and filter, that share a quantity kind, across every plot in the group. There is no way to leave an axis out or to group axes by anything else. Every layer that draws gate values (`ChannelPlot`, `SoundingPlot`) uses `dbdt_abs_pT` whatever its channel, so the low and high moments share one range.
- The current sounding is not an axis link: it lives in `ProcessContext` and reaches each layer as a parameter. Unlinking an axis leaves it alone.
- `SoundingResistivityPlot` draws the model as staircases, resistivity against elevation (topography minus depth, quantity kind `elevation_m`), baked once on the GPU into flat columns: every sounding as a translucent ensemble filtered by distance along line, and the current sounding on top in black. Its ranges are a fixed starting window (resistivity 1 to 5000 ohm.m, elevation from the topography down 600 m). It has no depth option. Gladly draws an axis that runs downward when a layer reports its range high-to-low, as `GateAnomalyPlot` does for its gates, so depth needs no gladly change.

## Open questions

### Part A: hidden gates

#### A1. How the hidden gates are chosen (decided: a)

| | choice | gains | costs |
|---|---|---|---|
| a | a list of gates, ranges allowed ("0-2, 7") | says exactly what is hidden; covers the early gates and any odd late one | must be set per pane |
| b | first and last gate shown | one pair of numbers | cannot hide a gate in the middle |
| c | automatic: hide every gate that is not in use at any sounding of the part | nothing to set; follows the processing | a partly culled gate still shows; a gate re-enabled by hand reappears; hides what an editor may want to see |

Decided 2026-12-02: a, gates chosen one by one (A2). A list says what is hidden and stays put. Option c can be added later as a menu shortcut that fills the list.

#### A2. How the gates are set (decided: b, which brings the field of a with it)

| | choice | gains | costs |
|---|---|---|---|
| a | a `hidden_gates` field in the layer's Configure form | no new UI | typing a list in a form |
| b | a "Gates" row in the plot's right-click menu: a checkbox per gate, writing the same field | quick, and shows every gate with its number | a small checklist in the menu |
| c | both | the menu for everyday use, the form for exact lists | |

Decided 2026-12-02: a checkbox for every gate in the plot's right-click menu. The checkboxes write the `hidden_gates` parameter, which also shows in the Configure form at no extra cost. PlotView already adds its own row to gladly's menu (the status-bar toggle), so the gate checkboxes follow the same path.

#### A3. Where it is saved and what it covers (decided: linked per channel, defaulting to the GEX)

| | choice | gains | costs |
|---|---|---|---|
| a | a parameter of the layer, saved with the workspace | each pane decides; nothing else changes | two panes on one channel are set separately |
| b | per dataset and channel for the whole workspace, every plot of that channel included | set once | the sounding plot loses the hidden gates too, where they are worth seeing |
| c | per project | set once per survey | a new kind of saved setting outside the workspace |

Decided 2026-12-02: the gate panes of one channel are linked, and the gates hidden before anyone ticks a box come from the GEX, by the same rule the processing uses when it joins a survey to its GEX. That rule turns off the first `RemoveInitialGates` gates of each channel, the gates the system description declares unusable because they sit in the transmitter turn-off. Those are the grey early gates of a low moment, so a new workspace hides them with nothing set. Like the processing's step on the way in, the default is implicit: it is worked out from the GEX each time and never written into the workspace, so only a box someone changes is saved.

- Linked: ticking a box in one pane's menu changes every profile, anomaly section and sounding plot in the workspace that draws the same channel. The sounding plot hides them too; ticking a gate back shows it there to judge or edit.
- Stored as each layer's `hidden_gates`: a change in the menu writes the same list into every gate layer of that channel, the way a typed axis limit is written into every linked plot. No new kind of saved setting is needed, and a list typed in one pane's Configure form stays that pane's own until the next menu change.
- No `hidden_gates` on a layer means the GEX default. A dataset without a GEX, or a channel without `RemoveInitialGates`, hides nothing. The menu gets a "GEX default" button beside "All" and "None", which clears the saved lists.

#### A4. How gates are numbered (decided: b)

| | choice | gains | costs |
|---|---|---|---|
| a | from 1, as the anomaly section's gate axis | matches what the plots show | differs from the gate keys and the GEX settings, which count from 0 |
| b | from 0, as the gate keys and GEX | one numbering with the processing settings | differs from the anomaly section; "gate 0" reads oddly |

Decided 2026-12-02: b. A gate's number is its gate key, the same index as in the GEX: gate 0 is gate 0, everywhere. The data's gate columns and the GEX gate times are aligned one to one, padded where a delivery starts its gates later than its GEX, so any other numbering would put the plots one gate off the processing settings.

- The checkboxes, `hidden_gates` and the GEX default all use gate keys.
- The anomaly section's gate axis drops its +1 and shows gate keys.
- The status bar's readout from a profile pick shows the gate key, not the position of the gate's tile among the tiles, so it stays right when a dataset's keys do not start at 0.

#### A5. What sets the |dB/dt| range (decided: b)

| | choice | gains | costs |
|---|---|---|---|
| a | the profile reports a range over the gates it shows, in use or not | hidden gates stop stretching the range | a not-in-use dip in a shown gate still does |
| b | the profile reports a range over the in-use values of the gates it shows; not-in-use values are drawn but never stretch it | grey gates and grey dips stop setting the range | a not-in-use value outside the range is drawn clipped at the edge |
| c | unchanged: the range comes from zoom, typed limits and the link | no change | the problem in the ticket stays |

Decided 2026-12-02: b, for `ChannelPlot`. Its build already visits every value, so the range costs no extra pass. Without in-use flags every value counts. The sounding plot keeps its fixed starting window, which no data can stretch. A range saved in the workspace still wins until Reset view, so a template that should follow the shown gates leaves the gate panes' vertical range unset.

### Part B: the sounding plot

#### B1. How not-in-use gates are drawn (decided: a)

| | choice | gains | costs |
|---|---|---|---|
| a | the profile's four states on the dots and the segments: the layer's color in use, green enabled by hand, grey not in use, red disabled by hand; a segment takes the worse end | one legend for both plots; the dip segments turn grey | the curve stays joined through grey gates |
| b | the line joins in-use gates only; not-in-use gates are grey dots with no line | the decay curve reads cleanly | an enabled-by-hand gate and its neighbors look different from the profile |

Decided 2026-12-02: a, for one convention across the editing plots. The states apply to the current sounding and the chosen soundings (B2) drawn on top.

#### B1a. The cloud of all soundings, error bars and the range (decided 2026-12-03)

Since this plan was first written, both sounding plots draw every sounding of the part behind the current one as a translucent cloud, red by default (`done/sounding-ensemble-heatmap.md`). Red already means "disabled by hand" in the in-use colors, so the cloud and the edit states had to be fitted together.

- The cloud's default color becomes a light blue (`ensembleColor`), so red keeps meaning "disabled by hand" and the four states read clearly on top of it.
- The cloud draws in-use values only: not-in-use and hand-disabled values drop out of it, pending edits included, so it shows the data that goes into the inversion. An edit updates it at once through the GPU edit texture (see Design), with no rebuild.
- Every chosen sounding and the current one are drawn as segments and dots, with error bars from the dataset's per-gate uncertainty (`STD_Ch0n`, relative): a vertical bar from value × (1 - STD) to value × (1 + STD) at each dot, clipped above zero on the log axis. The cloud has none.
- The starting |dB/dt| range is the range of in-use values over the part, one pass at build, linked with the same moment's profile through its link group (D1). It replaces the fixed 1e-12 to 1e-6 window, and works in whatever unit the data is stored in.

Not in this plan: the registered label of the |dB/dt| quantity kind says "(pT)", which matches neither the delivered nor the SI units. Stored data is moving to SI, and the label should follow that change.

#### B2. Which gestures edit gates in the sounding plot, and which soundings it shows (decided)

Options considered: the editor's shapes over the current sounding's dots only; the shapes plus Alt+click on a dot for one gate; a plain click on a dot.

Decided 2026-12-02: the sounding plot shows a set of soundings chosen in the profile, and is edited with the same Shift-drawn shapes as the profile.

- Choosing soundings: a plain click in the profile picks one sounding, as today, and clears the set. Alt+click (Option on a Mac) adds a sounding to the set, or takes it out again. Ctrl+click is no good on a Mac, where it is a right-click and opens the plot menu.
- Showing them: the sounding plot draws every sounding in the set as whole decay curves, in the four in-use states (B1). The set is independent of the editor's shape: whichever shape is picked, Alt+click only chooses soundings and never edits.
- The profile draws a marker line at every sounding in the set.
- Editing: a Shift-drawn shape in the sounding plot, any of the editor's shapes, applies the editor's action to the gates of every shown sounding whose dots fall inside it. A sideways band picks a time range of gates across all of them. The band's one-click strip is in meters of distance, which means nothing on a time axis, so plots whose x axis is not distance get a band width of 0 and a band click there selects nothing.

#### B2a. Choosing a stretch of soundings (decided: b)

At 10 Hz neighboring soundings are a few meters apart, so a stretch of line can hold dozens.

| | choice | gains | costs |
|---|---|---|---|
| a | Alt+click only, one sounding at a time | one gesture | slow for a stretch |
| b | a, plus Alt+drag along the profile to add every sounding in that distance range | a stretch in one move | gladly's pan must ignore a drag with Alt held, a one-line change |

Decided 2026-12-02: b, Alt+drag as well, with the set capped at 50 soundings, so a long drag cannot bury the plot. The ensemble behind already shows every sounding faintly.

#### B3. Which soundings an edit covers (decided: the shown set)

Decided 2026-12-02 by B2: an edit in the sounding plot covers the soundings it shows, the set chosen in the profile, and only the gates inside the shape. Whole-line gate culls still have the profile's up-and-down band.

#### B4. Whether the sounding plot uses the profile's edit path (decided: a)

| | choice | gains | costs |
|---|---|---|---|
| a | the same entries (dataset path, channel, gate key, global sounding index) through `applyInMemoryEdit`, so undo, the edit count and Save are shared | an edit shows in every plot at once and Save writes one diff | none found |
| b | a separate edit list for the sounding plot | | two lists to save, and the plots disagree until saved |

Decided 2026-12-02: a.

### Part C: axes and titles

#### C1. Where an axis gets its color (decided: c)

| | choice | gains | costs |
|---|---|---|---|
| a | automatically, from the layers drawn against it: a layer with one plain color reports it, and an axis whose layers all report the same color takes it | nothing to set | layers colored by a colorscale report nothing |
| b | an explicit `color` in the axis config, set in the Configure form | any color, any axis | must be set by hand in every pane |
| c | both: an explicit color wins, otherwise the automatic one | works with no setting and can be overridden | |

Decided 2026-12-02: c.

#### C2. An axis with several curves on it (decided: a)

| | choice | gains | costs |
|---|---|---|---|
| a | black, unless every curve on it has the same color | never misleading | no hint which curves share it |
| b | the first layer's color | always colored | suggests the axis belongs to one curve only |

Decided 2026-12-02: a. The same holds for an axis of a layer colored by a colorscale, such as the profile's per-gate colors, and for the x axis the curves share.

#### C3. What takes the color (decided: a)

| | choice | gains | costs |
|---|---|---|---|
| a | the axis line, ticks, tick labels and title | the clearest tie between curve and axis | a pale curve color gives pale labels |
| b | the line, ticks and title; tick labels stay black | numbers stay readable whatever the color | a weaker tie |

Decided 2026-12-02: a. The axis line, ticks, tick labels and title all take the curve's color.

#### C4. The lock cue (decided: c)

A locked axis draws its line red today, which a red curve's axis would copy.

| | choice | gains | costs |
|---|---|---|---|
| a | a locked axis is drawn dashed in its own color; the lock glyph by the title stays | the color keeps meaning "this curve"; the lock still shows | a new line style in gladly |
| b | the lock keeps red, over the curve color | no change | a red axis means two things |
| c | the lock glyph by the title only; the axis keeps its own color | the simplest cue; color keeps meaning "this curve" | the glyph sits at the title, so a hidden title needs it placed elsewhere |

Decided 2026-12-02: c. A locked axis no longer turns red; the lock glyph next to its title is the cue, in the axis's color. When the title is hidden, the glyph is drawn at the axis's far end instead, so a lock is never invisible.

#### C5. Readable titles (decided: b)

| | choice | gains | costs |
|---|---|---|---|
| a | fall back to the bare column name (`TxAltitude`, `PLNI`): `toDataGroup()` uses the fallback its own adapter already has | short titles everywhere, at once | no unit |
| b | a, plus quantity and unit for the common AEM columns in `XYZ_STATIC_QK`: transmitter altitude above ground and power-line noise | titles that say what and in what unit | a table to keep; a column mapped to a quantity kind links to every other axis of that kind |
| c | typed axis labels only (`axes.<id>.label`, possible today) | no code | must be typed in every pane |

Decided 2026-12-02: b. One caution: `alt` and `Alt` are mapped to altitude above ground today, and some deliveries hold the elevation of the system above the datum in that column, so the table should add only columns whose meaning is fixed and leave `Alt` as it is until a dataset says otherwise.

Whatever the answer, typed titles must show. The dropped labels in the two-axis pane (see What exists) are a bug, fixed in this part whichever option is chosen.

### Part D: a range per moment

#### D1. How the moments get separate ranges (decided: d)

| | choice | gains | costs |
|---|---|---|---|
| a | an unlink switch per axis (`axes.<id>.link: false`), a checkbox beside Lock in the axis menu | general, any quantity; small | set by hand in every pane; an unlinked low-moment profile also drops its link with the low-moment sounding plot |
| b | a quantity kind per channel (`dbdt_abs_pT_Ch01`, `..._Ch02`), same label | automatic: low links with low, high with high | a pane that shows both moments on one axis, such as a sounding plot with both decays, puts two quantity kinds on one axis, which gladly refuses |
| c | link x axes only | nothing to set | the profile and sounding plot of one moment no longer share a range; color bars across curtains stop following each other unless color axes are kept |
| d | a link group beside the quantity kind: an axis links with axes of the same group, by default its quantity kind; the gate layers default to quantity kind plus channel; `axes.<id>.link` sets a group by hand, or `false` for none | automatic per moment; a pane with both moments still works (its axis falls back to the plain quantity kind); a manual override for everything else | the largest change, in gladly's `PlotGroup` and axis config |

Decided 2026-12-02: d. It gives the moments their own ranges with nothing to set, keeps each moment's profile and sounding plot together, and keeps the distance axis and the current sounding shared. The manual group covers cases nobody has thought of yet, and `false` is option a.

### Part E: depth in the 1D model plot

#### E1. What a pane draws when the setting is absent (decided: b)

| | choice | gains | costs |
|---|---|---|---|
| a | elevation, as today; depth is chosen per pane (`y_axis: 'depth'`) | saved panes look as they do | every template must set it |
| b | depth for every pane | the wish, everywhere at once | a saved pane keeps its saved elevation range (for example 1250 to 2500 m), which shows nothing on a depth axis until a Reset view |

Decided 2026-12-02: b, depth for every 1D model pane unless it says `y_axis: 'elevation'`. To keep saved panes from showing nothing, a pane whose 1D model layer has no `y_axis` has the saved range of that layer's vertical axis cleared once as it loads, so it opens on the depth window. The cleared range goes out with the workspace's next save, as any other change does. The resistivity curtains beside it keep elevation.

Depth is below ground, read straight from the model's `dep_top` and `dep_bot`, so no topography column is needed. The depth axis has its own quantity kind (`depth_m`, already registered), so it no longer links with an elevation curtain beside it.

## Design

### gladly (one PR, through the YmerFlow fork)

- `axes.<id>.color` in the axis config (CSS color), applied to the axis line, tick marks, tick labels and title. Labels and title tint the atlas glyphs by their alpha (`MasterCanvas` billboard shader, a color uniform), so the atlas stays black.
- Automatic axis color (C1): a layer type may report a plain color through a new optional `LayerType.axisColor(parameters)`. An axis with no explicit color takes the color its spatial layers all report, and stays black otherwise.
- `lines` and `points` get a `color` parameter: a plain color used when there is no `vData`, reported for the axis. With `vData` the colorscale wins and nothing is reported.
- The lock cue (C4): a locked axis keeps its color, and only the lock glyph by its title shows the lock, drawn at the axis's far end when the title is hidden.
- `ZoomController` does not pan on a left drag with Alt held, so an app can use Alt+drag for its own gesture (B2a).
- Link groups (D1): `getAxisConfig` may return `xAxisLinkGroup` / `yAxisLinkGroup`; an axis whose layers agree on a group takes it, otherwise its quantity kind. `axes.<id>.link` (a string, or `false`) overrides it. `PlotGroup._updateAutoLinks` groups by that key instead of the quantity kind. Linked axes must still share a quantity kind.
- Tests (web-test-runner): an axis takes an explicit color, takes its layer's color, stays black with two colors or a colorscale; labels are tinted; a locked axis keeps its color and shows the lock glyph, with its title shown or hidden; two plots of one quantity kind in different link groups do not follow each other, an axis with `link: false` follows nothing, and one whose layers disagree falls back to its quantity kind.
- Docs: the axis config (`color`, `link`), `lines` and `points` (`color`), the layer type API (`axisColor`, the link groups).

### Ymerflow

Part A:

- `hidden_gates` on `ChannelPlot`, `GateAnomalyPlot` and `SoundingPlot`: a string such as "0-2, 7" of gate keys (A4). A small parser in `PlotView/` returns the gate keys, with a vitest.
- With no `hidden_gates`, a layer hides the first `RemoveInitialGates` gates of its channel, read from the dataset's GEX (`dataset.system`, `Channel<n>.RemoveInitialGates`), which the browser already loads for the gate times: gate keys 0 to `RemoveInitialGates` - 1, counted from the same origin as `NoGates`. A small function beside the parser returns this default, with a vitest.
- Gate keys everywhere (A4): `GateAnomalyPlot` stops adding 1 to its gate axis, and the profile pick's status-bar readout shows the gate key instead of the tile position.
- A change in the menu writes the new list into every gate layer of the same channel in the workspace and persists them all, as the typed axis limits do (`saveAllPlots`). "GEX default" removes `hidden_gates` from those layers.
- `ChannelPlot` keeps one tile per gate, so the tile-to-gate mapping of the edit path holds, and gives a hidden gate's vertices `NaN`, which the shader already drops. A hidden gate is neither drawn nor selected.
- `GateAnomalyPlot` drops a hidden gate's cells the same way and narrows its gate axis to the shown gates.
- `SoundingPlot` drops a hidden gate's vertices in its shader, through a per-gate mask beside its values, in the ensemble and the current sounding alike.
- Range (A5): `ChannelPlot` reports a |dB/dt| range over the in-use values of its shown gates, pending edits included, when it builds. Once the GPU edit path lands (part B), an edit no longer rebuilds, so a cull narrows the range at the next build or Reset view.
- The right-click menu gets a "Gates" section for a plot holding one of these layers: a checkbox for every gate of the layer's channel, ticked for shown, written to `hidden_gates` and persisted like the status-bar toggle. A moment can have 30 to 40 gates, so the boxes sit in a compact grid, ten to a row, each labeled with its gate key, with "All", "None" and "GEX default" beside them. A gate with no in-use sounding in the part has a grey label, so a moment's unused early gates are easy to find. A change applies at once, without closing the menu. A pane with two such layers gets one grid per layer, titled by channel.

Part B:

- Speed (2026-12-03). Rebuilding a layer on every edit already costs about a second in the profile (`inuse-flag-editor-gpu.md`), and the sounding plot's cloud holds every sounding of the part, so part B must not rebuild on an edit. It builds on that GPU edit plan: pending edits live in a GPU texture (`DiffColumn`) that the shaders read, and an edit only writes texels and schedules a render. `SoundingPlot` reads the dataset's InUse flags and the same edit texture at (sounding, gate) to draw the four states on the chosen curves and to drop not-in-use values from the cloud (B1a). That GPU edit path lands first, built by that plan's author (decided 2026-12-03), to the needs listed below.
- `SoundingPlot` gets `inUseMode` and a selection of its own (`inuse_sounding`), never the profile's `inuse_brush`: gladly links same-named selections across plots and copies their masks, which would push the profile's large mask into the sounding plot on every lasso.
- The sounding set (B2): `ProcessContext` keeps a list of selected soundings beside the current one (the last one chosen), not saved, as the current sounding is not. A plain click in the profile sets it to one sounding; Alt+click adds or removes one; Alt+drag adds a distance range (B2a), up to 50. `PlotView` passes the set to the profile's marker sublayer and to `SoundingPlot` the way it passes the current sounding, so changing it is a uniform or small-column update with no rebuild, as on the fast path.
- `SoundingPlot` draws one curve per sounding in the set, segments, dots and error bars, in the in-use states; with one sounding it looks as today. The set (at most 50) reaches the shader as a short uniform array beside `u_currentSounding`, so changing it rebuilds nothing.
- Only the dots take the selection: the ensemble and segment sublayers set `selection: 'none'`, as the profile's marker does. `PlotView` adds `SoundingPlot` to the editing layer types, and a new `gateEditEntries(mask, gateKeys, soundingSet, applyIdx)` in `inUseEdits.js` maps a mask of one value per dot (sounding in the set, gate) to entries (B3), with a vitest. Entries go through `applyInMemoryEdit` (B4).
- The band width reaches only plots whose x axis is distance; the others get 0.
- gladly: `ZoomController` leaves a left drag with Alt held alone, so Alt+drag can choose soundings instead of panning (B2a b). This one line goes in the gladly PR of step 4, and Alt+drag waits for that release; Alt+click does not.

#### What part B needs from the GPU edit path

`inuse-flag-editor-gpu.md` as drafted keeps one edit texture per profile tile, in the profile's own vertex layout, held by the PlotView that draws it. That serves the profile alone. Part B, the anomaly section and the cloud need the following from it:

1. One edit grid per dataset path and channel, covering the part on screen: nSoundings by nGates, indexed by (sounding, gate key), each cell holding no override, enabled or disabled. Each layer maps its own geometry to grid cells: a profile vertex to its sounding and gate, an anomaly cell likewise, a sounding-plot vertex directly. This is the same grid shape the cloud's deferred selection-dimming describes (`done/sounding-ensemble-heatmap.md`), so one grid can serve both.
2. Shared by every plot in the workspace that draws that dataset and channel, so an edit made in any of them shows in all of them in the same frame. It cannot live in one PlotView's ref.
3. Written from any editing plot's selection: a lasso over profile segments, over anomaly cells, or over sounding-plot dots, each mapped to grid cells. Undo, Clear and the editor's three actions work the same from all of them.
4. No layer rebuild on an edit, in any plot: texel writes and a render only. Target: an edit on a line of about 10,000 soundings by 40 gates shows within a frame or two.
5. The dataset's own InUse flags as a second grid of the same shape, uploaded once, so a shader works out the four states, and whether a value is in use, from the two grids alone.
6. Save, the edit count and the saved diff format unchanged: Save still writes one diff per dataset, keyed by global sounding index through `apply_idx`, and the InUse editor's counts stay right.

A range that follows in-use values (A5, B1a) is worked out when a layer builds. With no rebuild on an edit, a cull moves it at the next build or Reset view, not at once.

Part C:

- `toDataGroup()` uses the bare column name as quantity kind for unmapped columns, and registers it, as `getQuantityKind` does.
- `XYZ_STATIC_QK` adds the columns of C5 with quantity kinds labeled with quantity and unit.
- `FlightlinePlot` and `SoundingPlot` report their `color` for the axis (C1). `ChannelPlot` and `GateAnomalyPlot` are colored by colorscales and report nothing, so their axes stay black.
- The dropped typed labels: found in the browser and fixed.

Part D:

- `ChannelPlot` and `SoundingPlot` return a y link group of `dbdt_abs_pT` plus their channel. The axis menu gets a "Linked" checkbox beside Lock, writing `axes.<id>.link: false`.

Part E:

- `SoundingResistivityPlot` gets `y_axis: 'elevation' | 'depth'`, default `'depth'` (E1). With depth its GPU bake writes the depth itself where it now writes topography minus depth, and the layer reports `depth_m` with a fixed starting window high-to-low (600 m to 0), so depth increases downward and no topography is needed. The ensemble and the current sounding follow the same setting.
- `PlotView` clears, once on load, the saved vertical range of a pane whose `SoundingResistivityPlot` has no `y_axis` (E1), so a pane saved with an elevation range opens on the depth window.

Docs: the user guide's PlotView and InUse editor sections (hidden gates, choosing soundings with Alt+click and Alt+drag, editing in the sounding plot, axis colors, the Linked checkbox, depth in the 1D model plot), and `docs/frontend/widgets.md` for the layer parameters.

## Implementation

Steps 1 to 3 need no gladly change and can go in any order; only step 3's Alt+drag waits for step 4's release. Step 3 also waits for the GPU edit path (`inuse-flag-editor-gpu.md`).

1. Ymerflow, one PR, closing YmerFlow/ymerflow-business#191: part A, C5's titles and the dropped typed labels. Checked in the running app: a new workspace hides each channel's GEX initial gates with nothing set; ticking a gate in one pane changes every pane of that channel and leaves the other channel alone; "GEX default" restores the start; the range follows; editing still works on the shown gates; Save and reload keep the setting; the two-axis pane shows its typed titles.
2. Ymerflow, one PR, closing YmerFlow/ymerflow-business#200: depth in the 1D model plot. Checked in the running app: a new 1D model pane reads depth, 0 at the top and increasing downward, ensemble and current sounding alike; a pane saved with an elevation range opens on the depth window; `y_axis: 'elevation'` still draws elevation.
3. Ymerflow, one PR, closing YmerFlow/ymerflow-business#192: part B. Checked in the running app: the four states on a sounding with not-in-use early gates; a light-blue cloud of in-use values that loses a culled gate at once; error bars on the chosen soundings; an edit with no layer rebuild (timed); Alt+click several soundings in the profile, each drawn in the sounding plot with a marker in the profile; a plain click clears the set; each shape with Enable, Disable and Clear edits the chosen gates of every shown sounding and no other; the edit shows in the profile at once; undo; Save writes one diff with the profile's edits.
4. gladly, one PR to `redhog/gladly` from the YmerFlow fork: the gladly items above. Then a release (the maintainer's step).
5. Ymerflow, one PR on that release, closing YmerFlow/ymerflow-business#193 and YmerFlow/ymerflow-business#194: the axis color and link group wiring. Checked in the running app: a two-axis pane with two colored curves; a lock on a colored axis; a profile pane stays black; zooming the low-moment profile moves the low-moment sounding plot and leaves the high-moment panes alone; the distance axis and the current sounding stay shared; the Linked checkbox unlinks one axis.

Roughly half a day each for steps 1 and 2, a day for step 3, a day and a half for step 4 with its tests and docs, and half a day for step 5, plus the wait for review and the release.

## Not changing

- The data and its in-use flags: hiding a gate is view-only.
- How the profile and the anomaly section edit, and Save.
- The sign of the values: the sounding plot still draws |dB/dt|. Marking negative values apart is a separate wish.
- Axes of layers colored by a colorscale stay black.
- Which sounding a pinned layer shows. A 1D model pinned to another process's dataset draws its current sounding at the current sounding's row number, so it shows nothing, or another place's model, whenever the two datasets' rows differ (`soundingMatch.js` defers matching them by distance along line). That is its own ticket, YmerFlow/ymerflow-business#199, even though part E touches the same layer.
