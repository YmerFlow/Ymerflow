# Resistivity curtain: topography, sensor and DOI lines, and a DOI fade

**State:** decided 2026-12-03
**Labels:** enhancement, frontend
**Tracking:** Part of YmerFlow/ymerflow-business#207

## Motivation

A resistivity curtain is read against a few reference lines: the ground surface, the height the system flew, and how deep the model can be trusted. Drawing them today means stacking line layers over the curtain by hand, and that does not work. The curtain's vertical axis is elevation, and no column holds the system's elevation under that quantity: `Alt` is mapped to altitude above ground although some deliveries hold the frame's elevation above the datum in it, and the inversion's transmitter altitude is a height above the ground, not an elevation.

So the curtain draws the lines itself, from the model's own columns, as options that are on whenever the data is there. It also fades the model below the depth of investigation (DOI), and the 1D model plot marks the DOI the same way.

## What exists

- `ResistivityCurtain` (2D) draws one instanced quad per model cell, at elevation = topography minus depth. Topography comes from `topo_column`, or the first of `Topography`, `topo` and `elevation` in the flightlines. The current-sounding marker is a separate sublayer drawn through the layer type's own shader, with `selection: 'none'`. There are no lines and no DOI.
- The inversion's `smooth_model` output carries, in its flightlines, `TxAltitude` (the transmitter's height above ground the inversion used), `Topography`, `DEM`, and `doi_upper` and `doi_lower` as depths below ground [m]. Its layer data carries `doi_layer` (0 above DOI upper, 1 between, 2 below DOI lower) and `cumulative_sensitivity`. On one 40-layer model reaching 650 m, `doi_upper` runs 244-419 m and `doi_lower` 329-530 m.
- `SoundingResistivityPlot` (the 1D model) plots depth by default and draws a chosen set of soundings, per `plotview-gates-and-axis-colors.md` (parts E and B). For a model pinned from another process, finding the chosen soundings in the model's own rows needs the cross-dataset sounding match (`cross-dataset-current-sounding.md`).
- The 3D curtain draws its outline as thin screen-space ribbon quads, because WebGL cannot widen a line primitive.

## Decisions (2026-12-03)

1. The curtain draws four lines, each with its own checkbox:
   - topography: black, solid, at the topography;
   - sensor: red, solid, at topography plus `TxAltitude`;
   - DOI upper: black, dashed, at topography minus `doi_upper`;
   - DOI lower: black, dotted, at topography minus `doi_lower`.
2. A line is on by default whenever the curtain's dataset has the columns it needs, and simply absent otherwise. Unticking saves `false`.
3. The columns default to `TxAltitude`, `doi_upper` and `doi_lower`, each with an override (`sensor_column`, `doi_upper_column`, `doi_lower_column`), the way `topo_column` already works. The sensor line uses `TxAltitude` rather than `Alt`: it is the height the inversion placed the system above the model's surface, so the line sits where the model puts the system.
4. A line breaks where a sounding has no value and between flightlines; it never drops to zero.
5. DOI fade: each cell is faded toward the white background by its center depth against its sounding's DOI. Full strength above DOI upper, 50% between DOI upper and lower, 30% below DOI lower. Both levels are settable (`doi_fade_between`, `doi_fade_below`). On by default when the DOI columns exist.
6. The 1D model plot, with one sounding shown, draws that sounding's DOI upper and lower as horizontal lines in the same two styles, on by default when the DOI columns exist. With several chosen soundings it draws no DOI lines; instead each resistivity staircase fades by its own DOI, at the same two levels.

## Design

Ymerflow only; no gladly change.

- `ResistivityCurtain` schema: `show_topography`, `show_sensor`, `show_doi_upper`, `show_doi_lower` (booleans; absent means on when the data exists), the three column overrides, `doi_fade` (boolean; absent means on when the DOI columns exist), `doi_fade_between` (default 0.5) and `doi_fade_below` (default 0.3).
- The lines are extra sublayers of the curtain, each `selection: 'none'`, drawn through the layer type's shader with a line branch, as the marker is. Each segment between two neighboring soundings of one flightline is a thin screen-space ribbon quad, about 1.5 px wide, as the 3D curtain's outline is. Color and dash pattern are per-sublayer uniforms, passed as functions because all sublayers share one compiled program. Dashes and dots come from the fragment's screen position along the line: dashed 8 px on and 4 off, dotted 2 on and 3 off.
- Each line's elevation per sounding is worked out once at build: the topography; topography plus `TxAltitude`; topography minus `doi_upper`; topography minus `doi_lower`. A segment with a missing end is dropped. The sensor line's elevations join the elevation range the curtain reports, so the line is in view.
- The fade is a per-cell weight (1, the between level or the below level), worked out at build from the cell's center depth against its sounding's `doi_upper` and `doi_lower`, and the fragment mixes the cell's color toward white by one minus that weight. It uses the DOI depths rather than `doi_layer`, so the same rule serves a model without `doi_layer` and the curtain and the 1D model agree.
- The plot's right-click menu gets a "Curtain" section for a plot holding a curtain: the four line checkboxes and the fade checkbox, written to the layer and persisted like the status-bar toggle. Only lines the data can draw are listed.
- `SoundingResistivityPlot`: the DOI lines are two short horizontal sublayers at the current sounding's DOI depths, read through the current-sounding uniform, so moving the sounding rebuilds nothing. With several chosen soundings, each staircase vertex carries a fade weight from its depth against that sounding's DOI, and the lines are not drawn.
- Tests (vitest): the line elevations, with gaps and flightline breaks; the fade weight of a cell above, between and below the DOI.
- Docs: the curtain and 1D model in the user guide, and the layer parameters in `docs/frontend/widgets.md`.

## Implementation

One Ymerflow PR, closing the ticket. Checked in the running app on an inversion with DOI columns:

- all four lines on by default, each hidden by its checkbox and back again, saved with the workspace;
- a model without DOI columns shows the topography and sensor lines only, and no fade;
- dashes and dots readable when zoomed in and out;
- the fade at the two levels, and off when unticked;
- the 1D model's DOI lines move with the current sounding;
- with several chosen soundings, faded staircases and no lines.

The several-soundings part of the 1D model waits for the chosen-set work in `plotview-gates-and-axis-colors.md` (part B), and for a pinned model also for the cross-dataset sounding match. The rest does not wait.

About a day.

## Not changing

- The 3D curtain.
- The `Alt` mapping in `XYZ_STATIC_QK`, which is wrong for deliveries that hold an elevation in it. That is a fix of its own.
- A general "offset by topography" option for line layers, the first idea for drawing these lines; the checkboxes replace it for now.
- A display of `cumulative_sensitivity`.
