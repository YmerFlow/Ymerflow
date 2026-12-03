import { LayerType, registerLayerType, AXIS_GEOMETRY } from 'gladly-plot';
import { resolveDataPath, getFrom, getKeys, toFloat32Array } from '../colorUtils.js';
import { HEIGHT_COLUMNS, findHeightColumn, gateAnomalyColumn, heightAnomaly, heightCorrectedColumn } from '../gateAnomaly.js';
import { globalSoundingIndex, soundingState } from '../inUseEdits.js';
import { selectSoundingOnClick } from '../soundingMatch.js';
import { hiddenGateKeys, hiddenGatesSchema } from '../hiddenGates.js';
import { MARKER_HALF_WIDTH, markerXUniforms, currentSoundingSchema, showCurrentSoundingSchema } from './soundingLineMarker.js';

const X_AXES = Object.keys(AXIS_GEOMETRY).filter(a => AXIS_GEOMETRY[a].dir === 'x');
const Y_AXES = Object.keys(AXIS_GEOMETRY).filter(a => AXIS_GEOMETRY[a].dir === 'y');

// Per-vertex unit-quad corners for instanced cell rendering (two CCW triangles)
const QUAD_CX = new Float32Array([0, 1, 1, 0, 1, 0]);
const QUAD_CY = new Float32Array([0, 0, 1, 0, 1, 1]);

// A gate-by-distance section of one channel: x is xdist, y the gate key (as in the GEX,
// gate 0 first, early at the top), and each cell is colored by the gate's value against its own running median
// along the line (see gateAnomaly.js), brown below and green above, clipped at
// ±range_decades. Cells are laid out gate by gate (cell t * nSoundings + i), the order
// cellEditEntries() in inUseEdits.js maps a lasso back through.

// The section's numbers depend only on the data, the in-use mask, the window and the height
// correction, not on pending edits, so they are kept between the re-renders every edit causes.
const sectionCache = new WeakMap();   // Gate_<channel> column map → { inuseDict, windowM, height, cells }

// `height` is the transmitter height column [m] when the height correction is on, else null.
function buildCells(xdist, yDataDict, inuseDict, windowM, height) {
  const gateKeys = getKeys(yDataDict).sort((a, b) => a - b);
  const nS = xdist.length;
  const nCells = nS * gateKeys.length;

  // Cell edges halfway to the neighboring soundings, on the same line.
  const left = new Float32Array(nS), right = new Float32Array(nS);
  for (let i = 0; i < nS; i++) {
    const hasPrev = i > 0 && xdist[i - 1] <= xdist[i];
    const hasNext = i < nS - 1 && xdist[i + 1] >= xdist[i];
    const halfPrev = hasPrev ? (xdist[i] - xdist[i - 1]) / 2 : null;
    const halfNext = hasNext ? (xdist[i + 1] - xdist[i]) / 2 : null;
    left[i]  = xdist[i] - (halfPrev ?? halfNext ?? 0.5);
    right[i] = xdist[i] + (halfNext ?? halfPrev ?? 0.5);
  }

  const x0 = new Float32Array(nCells), x1 = new Float32Array(nCells), gate = new Float32Array(nCells);
  const diff = new Float32Array(nCells), hasDiff = new Float32Array(nCells);
  const eta = height ? heightAnomaly(xdist, height, windowM) : null;
  gateKeys.forEach((gateKey, t) => {
    const inuseArr = inuseDict ? getFrom(inuseDict, gateKey) : null;
    const anomaly = gateAnomalyColumn(xdist, getFrom(yDataDict, gateKey), inuseArr, windowM);
    const column = eta ? heightCorrectedColumn(xdist, anomaly, eta, inuseArr).column : anomaly;
    for (let i = 0; i < nS; i++) {
      const c = t * nS + i;
      x0[c] = left[i];
      x1[c] = right[i];
      gate[c] = Number(gateKey);   // the gate key, the same number as in the GEX
      if (Number.isFinite(column[i])) { diff[c] = column[i]; hasDiff[c] = 1; }
    }
  });

  let xMin = Infinity, xMax = -Infinity;
  for (let i = 0; i < nS; i++) {
    if (left[i] < xMin) xMin = left[i];
    if (right[i] > xMax) xMax = right[i];
  }
  return { gateKeys, nS, x0, x1, gate, diff, hasDiff, xRange: [xMin, xMax] };
}

// The axis ranges for the shown gates: xdist [m] as built, and the gate axis narrowed to the
// gates not hidden, each gate a band one unit tall around its key. Reversed, so early gates
// are at the top. With every gate hidden the gate axis keeps all of them.
function sectionDomains(cells, hidden) {
  const shown = cells.gateKeys.map(Number).filter(k => !hidden.has(k));
  const keys = shown.length ? shown : cells.gateKeys.map(Number);
  const gateMin = Math.min(...keys), gateMax = Math.max(...keys);
  return { xdist_m: cells.xRange, gate_number: [gateMax + 0.5, gateMin - 0.5] };
}

function cachedCells(xdist, yDataDict, inuseDict, windowM, height) {
  const hit = sectionCache.get(yDataDict);
  if (hit && hit.inuseDict === inuseDict && hit.windowM === windowM && hit.height === height
      && hit.cells.nS === xdist.length) return hit.cells;
  const cells = buildCells(xdist, yDataDict, inuseDict, windowM, height);
  sectionCache.set(yDataDict, { inuseDict, windowM, height, cells });
  return cells;
}

registerLayerType('GateAnomalyPlot', new LayerType({
  name: 'GateAnomalyPlot',

  getAxisConfig: (parameters) => ({
    xAxis: parameters.xAxis ?? 'xaxis_bottom',
    xAxisQuantityKind: 'xdist_m',
    yAxis: parameters.yAxis ?? 'yaxis_left',
    yAxisQuantityKind: 'gate_number',
  }),

  vert: `#version 300 es
    precision mediump float;
    in float cx, cy;
    in float x0, x1, gate, diff, has_diff, inuse_state;
    in float isMarker;
    uniform float u_markerX;
    uniform float u_markerVisible;
    out float vDiff;
    out float vHasDiff;
    out float vInuseState;
    out float vMarker;
    void main() {
      vMarker = isMarker;
      // A hidden gate's cells carry gate = NaN: dropped offscreen, so neither drawn nor selected.
      if (isMarker < 0.5 && gate != gate) { gl_Position = vec4(2.0, 2.0, 0.0, 1.0); return; }
      if (isMarker > 0.5) {
        // Current-sounding marker: thin full-height vertical bar at u_markerX (the sounding's xdist).
        vDiff = 0.0; vHasDiff = 0.0; vInuseState = 0.0;
        if (u_markerVisible < 0.5) { gl_Position = vec4(2.0, 0.0, 0.0, 1.0); return; }
        gl_Position = vec4(plot_pos(vec2(u_markerX, 0.0)).x + (cx - 0.5) * 2.0 * ${MARKER_HALF_WIDTH.toFixed(5)}, cy > 0.5 ? 1.0 : -1.0, 0.0, 1.0);
        return;
      }
      // gladly's lasso captures one position per cell (u_mode 1); give it the cell center,
      // so a cell is selected when its center is inside the lasso.
      float u = u_mode > 0.5 ? 0.5 : cx;
      float v = u_mode > 0.5 ? 0.5 : cy;
      gl_Position = plot_pos(vec2(mix(x0, x1, u), gate - 0.5 + v));
      vDiff = diff;
      vHasDiff = has_diff;
      vInuseState = inuse_state;
    }
  `,

  // inuse_state as in inUseEdits.js. Manually enabled is blue rather than ChannelPlot's
  // green, which would read as data on this color scale; no reds in the scale, so manually
  // disabled stays red.
  frag: `#version 300 es
    precision mediump float;
    uniform float range_decades;
    uniform vec4 bad_color;
    in float vDiff;
    in float vHasDiff;
    in float vInuseState;
    in float vMarker;
    // matplotlib's BrBG, as on the drawing sheets: brown below the median, white at it,
    // green above.
    const vec3 BRBG[11] = vec3[11](
      vec3(0.329, 0.188, 0.020), vec3(0.549, 0.318, 0.039), vec3(0.749, 0.506, 0.176),
      vec3(0.875, 0.761, 0.490), vec3(0.965, 0.910, 0.765), vec3(0.961, 0.961, 0.961),
      vec3(0.780, 0.918, 0.898), vec3(0.502, 0.804, 0.757), vec3(0.208, 0.592, 0.561),
      vec3(0.004, 0.400, 0.369), vec3(0.000, 0.235, 0.188));
    vec3 brbg(float t) {
      float p = clamp(t, 0.0, 1.0) * 10.0;
      int i = int(min(floor(p), 9.0));
      return mix(BRBG[i], BRBG[i + 1], p - float(i));
    }
    void main() {
      if (vMarker > 0.5) { fragColor = gladly_apply_color(vec4(1.0, 0.0, 0.0, 1.0)); return; }
      vec3 base = vHasDiff > 0.5 ? brbg(0.5 + 0.5 * vDiff / range_decades) : bad_color.rgb;
      vec3 color;
      if (vInuseState > 2.5)      color = mix(base, vec3(0.85, 0.1, 0.1), 0.7);
      else if (vInuseState > 1.5) color = bad_color.rgb;
      else if (vInuseState > 0.5) color = mix(base, vec3(0.15, 0.35, 0.95), 0.55);
      else                        color = base;
      fragColor = gladly_apply_color(vec4(color, 1.0));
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
        description: 'Show four-state InUse overlay and edit with the InUse Editor',
      },
      selection: {
        type: 'string',
        default: 'inuse_brush',
        description: 'Brush selection channel name for inUseMode edits; empty string disables selection',
      },
      window_m: {
        type: 'number',
        default: 500,
        exclusiveMinimum: 0,
        description: 'Running median half-width along the line [m]: each sounding is compared with the in-use soundings within ± this distance',
      },
      range_decades: {
        type: 'number',
        default: 0.5,
        exclusiveMinimum: 0,
        description: 'Color range [decades]: ±0.5 is ×0.3 to ×3 the median; values beyond are clipped',
      },
      altitude_correction: {
        type: 'boolean',
        default: false,
        description: 'Remove the part of each gate\'s anomaly that fast transmitter-height changes explain: one least-squares slope per gate per line, fitted on in-use cells',
      },
      altitude_column: {
        type: 'string',
        default: '',
        description: `Transmitter height above ground [m] for altitude_correction; empty means the first of ${HEIGHT_COLUMNS.join(', ')} in any case`,
      },
      bad_color: {
        type: 'array',
        items: { type: 'number' },
        minItems: 4,
        maxItems: 4,
        default: [0.82, 0.82, 0.82, 1.0],
        description: 'RGBA color for cells not in use or without a value',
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
    if (!flightlines?.xdist?.length || !layer_data) return [];

    const channel   = parameters.channel || 'Ch01';
    const yDataDict = layer_data[`Gate_${channel}`];
    if (!yDataDict || getKeys(yDataDict).length === 0) return [];
    const inuseDict = layer_data[`InUse_${channel}`];

    const windowM = parameters.window_m ?? 500;
    let height = null;
    if (parameters.altitude_correction) {
      const column = findHeightColumn(flightlines, parameters.altitude_column);
      if (!column) {
        // Drawing the uncorrected section here would look corrected; draw nothing instead.
        console.error(`[GateAnomalyPlot] altitude_correction is on but ${parameters.altitude_column
          ? `the dataset has no column "${parameters.altitude_column}"`
          : `no height column was found (looked for ${HEIGHT_COLUMNS.join(', ')}, in any case)`}; drawing nothing`);
        return [];
      }
      height = flightlines[column];
    }
    const cells = cachedCells(toFloat32Array(flightlines.xdist), yDataDict, inuseDict, windowM, height);
    const { gateKeys, nS } = cells;

    // Hidden gates (view-only): their cells keep their place in the layout, so the lasso mask
    // still maps back through cellEditEntries(), but get gate = NaN, which the shader drops.
    // A copy, so the cached section is never changed.
    const hidden = hiddenGateKeys(parameters, dataset);
    const gateAttr = hidden.size ? cells.gate.map(g => (hidden.has(g) ? NaN : g)) : cells.gate;
    const domains = sectionDomains(cells, hidden);

    // Pending edits: _inMemoryDiffs[datasetPath][channel], as for ChannelPlot.
    const channelDiff = parameters.inUseMode
      ? (rawData?._inMemoryDiffs?.[parameters.dataset]?.[channel] ?? null)
      : null;
    const applyIdx = flightlines.apply_idx;
    const inuseState = new Float32Array(nS * gateKeys.length);
    gateKeys.forEach((gateKey, t) => {
      const inuseArr = inuseDict ? getFrom(inuseDict, gateKey) : null;
      for (let i = 0; i < nS; i++) {
        inuseState[t * nS + i] = soundingState(i, globalSoundingIndex(applyIdx, i), gateKey, inuseArr, channelDiff);
      }
    });

    const nCells = nS * gateKeys.length;
    const divisors = { x0: 1, x1: 1, gate: 1, diff: 1, has_diff: 1, inuse_state: 1, isMarker: 1 };
    const xdist = toFloat32Array(flightlines.xdist);
    const uniforms = {
      range_decades: parameters.range_decades ?? 0.5,
      bad_color: parameters.bad_color ?? [0.82, 0.82, 0.82, 1.0],
      ...markerXUniforms(parameters, xdist),
    };

    // Data sublayer: the cell instances only (first sublayer → its statics bake). Inherits
    // parameters.selection, so a lasso mask is exactly nCells — no marker element — which is
    // what cellEditEntries()'s strict ownership guard checks for.
    const dataLayer = {
      attributes: {
        cx: QUAD_CX, cy: QUAD_CY,
        x0: cells.x0, x1: cells.x1, gate: gateAttr,
        diff: cells.diff, has_diff: cells.hasDiff, inuse_state: inuseState,
        isMarker: new Float32Array(nCells),
      },
      attributeDivisors: divisors,
      uniforms,
      domains,
      primitive: 'triangles',
      vertexCount: 6,
      instanceCount: nCells,
    };

    // Always-present current-sounding marker as its own sublayer: a single instance carrying
    // isMarker=1, drawn as a thin vertical bar at u_markerX. selection: 'none' keeps it out of
    // every lasso mask; position/visibility come from the u_marker* uniforms (fast path).
    const markerLayer = {
      attributes: {
        cx: QUAD_CX, cy: QUAD_CY,
        x0: new Float32Array([0]), x1: new Float32Array([0]), gate: new Float32Array([0]),
        diff: new Float32Array([0]), has_diff: new Float32Array([0]), inuse_state: new Float32Array([0]),
        isMarker: new Float32Array([1]),
      },
      attributeDivisors: divisors,
      uniforms,
      domains,
      primitive: 'triangles',
      vertexCount: 6,
      instanceCount: 1,
      selection: 'none',
    };

    return [dataLayer, markerLayer];
  },

  // Instances are laid out gate-major (instance = t*nS + sounding), so the hit instance
  // maps to flightlines row index % nS, in the gate at position floor(index / nS); `gate` is
  // that gate's key, as in the GEX.
  pickInfo(regl, parameters, data, plot, layer, { index }) {
    const dataset = resolveDataPath(plot?._rawData, parameters.dataset);
    const nS = dataset?.flightlines?.xdist?.length;
    if (!nS) return { dataIndex: null };
    const t = Math.floor(index / nS);
    const gateKeys = getKeys(dataset.layer_data?.[`Gate_${parameters.channel || 'Ch01'}`]).sort((a, b) => a - b);
    return { dataIndex: index % nS, gate: gateKeys[t] != null ? Number(gateKeys[t]) : t };
  },
  onClick: selectSoundingOnClick,
}));
