// Multi-value reference fields in a plot config.
//
// A plot layer references a dataset / process-version / column through a reference
// field, whose value is a bare path string (legacy) or an ordered array of path-string
// alternatives (see datamodel/pathList.js). gladly only ever sees a single resolvable
// string per param, so before a config is handed to gladly we collapse every
// reference-field array to its first-resolving alternative (or omit the param when none
// resolve). The editor keeps binding the raw config (the array), so only the
// gladly-facing copy is collapsed; reexpandRefs is the inverse, used when gladly's
// defaults-populated config is persisted back so the raw alternatives are not clobbered.
import { getLayerType } from 'gladly-plot';
import { chooseResolved } from '../../datamodel/pathList';

// x-format markers of the three combobox reference modes.
const REFERENCE_FORMATS = new Set(['datasetPath', 'processVersion', 'expression']);

// Every property of a layer schema that is a reference field (one of the three modes).
export function referenceFieldNames(schema) {
  const names = [];
  for (const [k, prop] of Object.entries(schema?.properties || {}))
    if (prop && REFERENCE_FORMATS.has(prop['x-format'])) names.push(k);
  return names;
}

// The reference fields of a layer of the given type, from its gladly schema, or [].
// The schema is called with {} — only its static x-format markers matter, not any
// data-driven column enums (the same call datasetDrop.js makes, data-free here).
function layerRefFields(type) {
  let schema;
  try { schema = getLayerType(type).schema({}); } catch { return []; }
  return referenceFieldNames(schema);
}

// The single non-null `{ Type: params }` entry of a layer spec, or null.
function soleEntry(spec) {
  if (!spec || typeof spec !== 'object') return null;
  const entries = Object.entries(spec).filter(([, v]) => v != null);
  return entries.length === 1 ? entries[0] : null;
}

// Collapse every reference-field *array* in a config to its first-resolving alternative
// (via chooseResolved), omitting the param when none resolve. Bare-string reference
// fields and non-reference params (including non-reference arrays) are left untouched —
// collapse is schema-guided, not "any array value". Returns the config unchanged (same
// ref) when there is nothing to collapse, so legacy configs pass straight through.
//
// `datasetParts(datasetId) -> [partName]` (optional) lets the fallback decision reject a
// datasetPath alternative whose part tail does not exist — see chooseResolved.
export function collapseConfigRefs(config, activeProcess, processes, datasetParts) {
  if (!config?.layers?.length) return config;
  let changed = false;
  const layers = config.layers.map(spec => {
    const entry = soleEntry(spec);
    if (!entry) return spec;
    const [type, params] = entry;
    if (!params || typeof params !== 'object') return spec;
    let schema;
    try { schema = getLayerType(type).schema({}); } catch { return spec; }
    const props = schema?.properties || {};
    let next = params;
    for (const [field, prop] of Object.entries(props)) {
      const format = prop && prop['x-format'];
      if (!REFERENCE_FORMATS.has(format)) continue;
      const val = params[field];
      if (!Array.isArray(val)) continue;   // bare string (legacy) / computation object: leave as-is
      if (next === params) next = { ...params };
      const resolved = chooseResolved(val, activeProcess, processes, { format, datasetParts });
      if (resolved === undefined) delete next[field];
      else next[field] = resolved;
    }
    if (next === params) return spec;
    changed = true;
    return { [type]: next };
  });
  return changed ? { ...config, layers } : config;
}

// Restore raw reference-field values onto a gladly-produced config, layer-by-layer
// (layers are positionally identical). The inverse of collapseConfigRefs: gladly's
// defaults (axes, colorscales, …) are kept for every non-reference param, but each
// reference field is taken from the raw config — so persisting the round-tripped config
// never flattens the raw alternatives array back to the collapsed single string.
export function reexpandRefs(gladlyConfig, rawConfig) {
  if (!gladlyConfig?.layers || !rawConfig?.layers) return gladlyConfig;
  let changed = false;
  const layers = gladlyConfig.layers.map((spec, i) => {
    const entry = soleEntry(spec);
    const rawEntry = soleEntry(rawConfig.layers[i]);
    if (!entry || !rawEntry) return spec;
    const [type, params] = entry;
    const [rawType, rawParams] = rawEntry;
    if (type !== rawType || !params || typeof params !== 'object') return spec;
    const refFields = layerRefFields(type);
    let next = params;
    for (const field of refFields) {
      const rawVal = rawParams?.[field];
      if (rawVal === undefined) {
        if (field in next) { if (next === params) next = { ...params }; delete next[field]; }
      } else if (next[field] !== rawVal) {
        if (next === params) next = { ...params };
        next[field] = rawVal;
      }
    }
    if (next === params) return spec;
    changed = true;
    return { [type]: next };
  });
  return changed ? { ...gladlyConfig, layers } : gladlyConfig;
}
