import { LayerType, registerLayerType, AXIS_GEOMETRY } from 'gladly-plot';
import { resolveDataPath, getFrom, getKeys, toFloat32Array } from '../colorUtils.js';
import { globalSoundingIndex, soundingState } from '../inUseEdits.js';
import { selectSoundingOnClick } from '../soundingMatch.js';
import { hiddenGateKeys, hiddenGatesSchema } from '../hiddenGates.js';
import {
  markerLineTile, markerXUniforms, currentSoundingSchema, showCurrentSoundingSchema,
  MARKER_VERT_IN, MARKER_VERT_BRANCH, MARKER_FRAG_IN, MARKER_FRAG_BRANCH,
} from './soundingLineMarker.js';

const X_AXES = Object.keys(AXIS_GEOMETRY).filter(a => AXIS_GEOMETRY[a].dir === 'x');
const Y_AXES = Object.keys(AXIS_GEOMETRY).filter(a => AXIS_GEOMETRY[a].dir === 'y');

// inuse_state encoding (see inUseEdits.js):
//   0 = auto-enabled  (normal gate color)
//   1 = manually-enabled  (green tint)
//   2 = auto-disabled  (grey, like legacy bad_color)
//   3 = manually-disabled  (red tint)
// Segment state = max(s0, s1) so "worst" endpoint determines segment color.

registerLayerType('ChannelPlot', new LayerType({
  name: 'ChannelPlot',

  getAxisConfig: (parameters) => ({
    xAxis: parameters.xAxis ?? 'xaxis_bottom',
    xAxisQuantityKind: 'xdist_m',
    yAxis: parameters.yAxis ?? 'yaxis_left',
    yAxisQuantityKind: 'dbdt_abs_pT',
    colorAxisQuantityKinds: { '': 'gate_index' },
  }),

  vert: `#version 300 es
    precision mediump float;
    in float x;
    in float y;
    in float gate_index;
    in float inuse_state;
    ${MARKER_VERT_IN}
    out float vGateIndex;
    out float vInuseState;
    void main() {${MARKER_VERT_BRANCH}
      // y == NaN means this segment had an invalid (NaN/zero/inf) endpoint.
      if (y != y) {
        gl_Position = vec4(2.0, 0.0, 0.0, 1.0);
        return;
      }
      gl_Position = plot_pos(vec2(x, y));
      vGateIndex = gate_index;
      vInuseState = inuse_state;
    }
  `,

  frag: `#version 300 es
    precision mediump float;
    uniform vec4 bad_color;
    ${MARKER_FRAG_IN}
    in float vGateIndex;
    in float vInuseState;
    void main() {
      ${MARKER_FRAG_BRANCH}
      if (vInuseState > 2.5) {
        fragColor = gladly_apply_color(vec4(0.85, 0.1, 0.1, 1.0));
      } else if (vInuseState > 1.5) {
        fragColor = gladly_apply_color(bad_color);
      } else if (vInuseState > 0.5) {
        fragColor = gladly_apply_color(vec4(0.1, 0.8, 0.1, 1.0));
      } else {
        fragColor = map_color_(vGateIndex);
      }
    }
  `,

  schema: (data) => ({
    type: 'object',
    properties: {
      dataset: { type: 'string', 'x-format': 'datasetPath', 'x-target-mediatypes': [['application/x-aarhusxyz-data-msgpack'], ['application/x-aarhusxyz-msgpack']] },
      channel: { type: 'string', enum: ['Ch01', 'Ch02'], default: 'Ch01' },
      inUseMode: {
        type: 'boolean',
        default: false,
        description: 'Show four-state InUse overlay (auto/manual × enabled/disabled)',
      },
      selection: {
        type: 'string',
        default: 'inuse_brush',
        description: 'Brush selection channel name for inUseMode edits; empty string disables selection',
      },
      bad_color: {
        type: 'array',
        items: { type: 'number' },
        minItems: 4,
        maxItems: 4,
        default: [0.7, 0.7, 0.7, 1.0],
        description: 'RGBA color for auto-disabled (not-in-use) segments',
      },
      hidden_gates: hiddenGatesSchema,
      xAxis: { type: 'string', enum: X_AXES, default: 'xaxis_bottom' },
      yAxis: { type: 'string', enum: Y_AXES, default: 'yaxis_left' },
      showCurrentSounding: showCurrentSoundingSchema,
      currentSounding: currentSoundingSchema,
    },
    required: ['dataset', 'channel'],
  }),

  createLayer: function(regl, parameters, data, plot) {
    const rawData     = plot?._rawData ?? data;
    const dataset     = resolveDataPath(rawData, parameters.dataset);
    const flightlines = dataset?.flightlines;
    const layer_data  = dataset?.layer_data;
    if (!flightlines || !layer_data) return [];

    const xdistRaw = flightlines.xdist;
    if (!xdistRaw) return [];

    const channel   = parameters.channel || 'Ch01';
    const yDataDict = layer_data[`Gate_${channel}`];
    if (!yDataDict) return [];

    const inuseDict   = layer_data[`InUse_${channel}`];
    const badColor    = parameters.bad_color ?? [0.7, 0.7, 0.7, 1.0];
    const inUseMode   = !!parameters.inUseMode;

    // In inUseMode, read the per-dataset per-channel diff from the injected _inMemoryDiffs.
    // _inMemoryDiffs: { [datasetName]: { [channel]: Map<gateKey, Map<soundingIdx, 0|1>> } }
    const datasetName = parameters.dataset;
    const channelDiff = inUseMode
      ? (rawData?._inMemoryDiffs?.[datasetName]?.[channel] ?? null)
      : null;

    // Pending edits are keyed by global sounding index, inuseArr by part-local index.
    const applyIdx    = flightlines.apply_idx;
    const globalIdx   = (i) => globalSoundingIndex(applyIdx, i);

    const xdist       = toFloat32Array(xdistRaw);
    const N           = xdist.length;
    const nSegs       = N - 1;
    const gateIndices = getKeys(yDataDict).sort((a, b) => a - b);

    // Gates hidden in this pane (view-only). A hidden gate keeps its tile, so tile t is still
    // gate gateIndices[t] for the edit path, but every vertex is NaN: not drawn, not selected.
    const hidden = hiddenGateKeys(parameters, dataset);

    // The |dB/dt| range this layer reports: over the in-use values it draws, so grey
    // (not-in-use) gates and dips never stretch it, pending edits included. `all*` is the
    // same over every drawn value, the fallback when nothing drawn is in use.
    let useMin = Infinity, useMax = -Infinity, allMin = Infinity, allMax = -Infinity;
    const addToRange = (v, state) => {
      if (v < allMin) allMin = v;
      if (v > allMax) allMax = v;
      // States 0 and 1 are in use (see inUseEdits.js); 2 and 3 are not.
      if (state <= 1) {
        if (v < useMin) useMin = v;
        if (v > useMax) useMax = v;
      }
    };

    const allXs = [], allYs = [], allGateIdxs = [], allInuseStates = [], allIsMarker = [];

    for (let t = 0; t < gateIndices.length; t++) {
      const gateKey  = gateIndices[t];
      const isHidden = hidden.has(Number(gateKey));
      const yArr     = getFrom(yDataDict, gateKey);
      const inuseArr = inuseDict ? getFrom(inuseDict, gateKey) : null;

      const xs         = new Float32Array(nSegs * 2);
      const ys         = new Float32Array(nSegs * 2);
      const gateIdx    = new Float32Array(nSegs * 2).fill(Number(gateKey));   // colors by gate key
      const inuseState = new Float32Array(nSegs * 2);

      for (let i = 0; i < nSegs; i++) {
        const abs0 = Math.abs(Number(yArr[i]));
        const abs1 = Math.abs(Number(yArr[i + 1]));
        // A hidden gate is dropped like an invalid value: NaN, which the shader sends offscreen.
        const isInvalid = isHidden || !isFinite(abs0) || abs0 <= 0 || !isFinite(abs1) || abs1 <= 0;

        const s0 = soundingState(i,     globalIdx(i),     gateKey, inuseArr, channelDiff);
        const s1 = soundingState(i + 1, globalIdx(i + 1), gateKey, inuseArr, channelDiff);
        const segState = Math.max(s0, s1);

        xs[i * 2]             = xdist[i];
        xs[i * 2 + 1]         = xdist[i + 1];
        ys[i * 2]             = isInvalid ? NaN : abs0;
        ys[i * 2 + 1]         = isInvalid ? NaN : abs1;
        inuseState[i * 2]     = segState;
        inuseState[i * 2 + 1] = segState;

        // Only drawn values count toward the range, each end by its own in-use state.
        if (!isInvalid) {
          addToRange(abs0, s0);
          addToRange(abs1, s1);
        }
      }

      allXs.push(xs);
      allYs.push(ys);
      allGateIdxs.push(gateIdx);
      allInuseStates.push(inuseState);
      allIsMarker.push(new Float32Array(nSegs * 2));   // 0 for every data vertex
    }

    // The y range over in-use values, else over every drawn value; none when nothing is drawn.
    // A range saved in the workspace still wins over it until a Reset view.
    const domains = { gate_index: [Number(gateIndices[0]), Number(gateIndices[gateIndices.length - 1])] };
    if (useMin <= useMax) domains.dbdt_abs_pT = [useMin, useMax];
    else if (allMin <= allMax) domains.dbdt_abs_pT = [allMin, allMax];

    const markerUniforms = markerXUniforms(parameters, xdist);

    // Data sublayer: the per-gate tiles only (first sublayer → its statics bake). Inherits
    // parameters.selection, so a lasso mask is exactly gateKeys tiles — no marker element —
    // which is what the InUse edit path's strict ownership guard checks for.
    const dataLayer = {
      attributes: { x: allXs, y: allYs, gate_index: allGateIdxs, inuse_state: allInuseStates, isMarker: allIsMarker },
      uniforms: { bad_color: badColor, ...markerUniforms },
      domains,
      primitive: 'lines',
      lineWidth: 1,
    };

    // Always-present current-sounding marker as its own sublayer (a single 2-vertex vertical
    // line). selection: 'none' keeps it out of every lasso mask; position/visibility come from
    // the u_marker* uniforms (fast path). Same shader via the shared LayerType vert/frag.
    const marker = markerLineTile(
      { gate_index: new Float32Array([0, 0]), inuse_state: new Float32Array([0, 0]) });
    const markerLayer = {
      attributes: {
        x: [marker.x], y: [marker.y], gate_index: [marker.gate_index],
        inuse_state: [marker.inuse_state], isMarker: [marker.isMarker],
      },
      uniforms: { bad_color: badColor, ...markerUniforms },
      domains,   // the same as the data's, so the marker never widens the range
      primitive: 'lines',
      lineWidth: 1,
      selection: 'none',
    };

    return [dataLayer, markerLayer];
  },

  // Tiled per gate, primitive 'lines': a_pickId is per-vertex, vertices come in pairs
  // (xdist[i], xdist[i+1]) per segment, so the hit vertex maps to flightlines row
  // floor(index/2). Tile t is gate gateKeys[t]; `gate` is that gate key, as in the GEX.
  pickInfo(regl, parameters, data, plot, layer, { tile, index }) {
    const yDataDict = resolveDataPath(plot?._rawData, parameters.dataset)
      ?.layer_data?.[`Gate_${parameters.channel || 'Ch01'}`];
    const gateKeys = getKeys(yDataDict).sort((a, b) => a - b);
    return { dataIndex: Math.floor(index / 2), gate: gateKeys[tile] != null ? Number(gateKeys[tile]) : tile };
  },
  onClick: selectSoundingOnClick,
}));
