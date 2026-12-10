// Saved in-use edits live in one of two places (docs/plans/pipeline-edit-points.md):
// - on a pipeline's save point, a `save_intermediate_and_apply_diff` step whose args hold
//   the point's output dataset `name` and one `diff` URL. The editor loads that diff when
//   the point is plotted, and Save replaces it with the whole edited state;
// - in a process-level `diff` list (`apply_manual_edits`), one URL per save, replayed in
//   order. Each of those diffs holds only the edits of its own round.
import { resolveDatasetPath } from './processRef';
import { datasetIdFromRefUrl, datasetIdFromFileUrl } from './datasetUrl';

// What a plot's edits belong to. Edits are stored under the plot layer's dataset
// path — "current.<dataset>", "<process>.<version>.<dataset>", or a graph walk such
// as "current.<input>.<output>" (segments encoded, see datasetPath.js). Returns
// { process, versionObj, datasetName } for the version whose output was edited, or
// null if the path no longer resolves.
export function resolveEditTarget(path, activeProcess, processes) {
  const r = resolveDatasetPath(path, activeProcess, processes);
  if (!r) return null;
  return { process: r.process, versionObj: r.versionObj, datasetName: r.datasetName };
}

// ── In-memory edits ──────────────────────────────────────────────────────────
// The store every in-use editing layer writes to and reads from (ProcessContext holds it):
// diffs:   { [datasetPath]: { [channel]: Map<gateIndex, Map<soundingIndex, 0|1>> } }
// history: { [datasetPath]: snapshot[] }  (per-dataset undo stack)
// dirty:   { [datasetPath]: boolean }     (changed since a save point's edit loaded; Save
//                                          writes only dirty paths)

function _deepCopyDatasetDiff(datasetDiff) {
  const result = {};
  for (const [channel, channelMap] of Object.entries(datasetDiff)) {
    const newMap = new Map();
    for (const [gateIdx, soundingMap] of channelMap.entries()) {
      newMap.set(gateIdx, new Map(soundingMap));
    }
    result[channel] = newMap;
  }
  return result;
}

// `over` laid on top of `base`: where both hold an edit for a gate and sounding, `over`
// wins. Neither input is modified.
function _mergeDatasetDiffs(base, over) {
  const result = _deepCopyDatasetDiff(base);
  for (const [channel, channelMap] of Object.entries(over)) {
    if (!result[channel]) result[channel] = new Map();
    for (const [gateIdx, soundingMap] of channelMap.entries()) {
      result[channel].set(gateIdx, new Map([...(result[channel].get(gateIdx) ?? []), ...soundingMap]));
    }
  }
  return result;
}

export function inUseDiffReducer(state, action) {
  switch (action.type) {
    case 'LOAD': {
      // A save point's saved edit, loaded into the editor. Loading is not a change: the path
      // is clean until the person edits it, and a clean path's edit is replaced by a newer
      // load (the path now names another version). On a dirty path the person lassoed
      // before the load finished; their edits are kept on top of the loaded one, in every
      // undo step, so Save still writes the whole edit for the point.
      const { datasetName, diff } = action;
      if (state.dirty[datasetName]) {
        return {
          ...state,
          diffs: { ...state.diffs, [datasetName]: _mergeDatasetDiffs(diff, state.diffs[datasetName] ?? {}) },
          history: {
            ...state.history,
            [datasetName]: (state.history[datasetName] ?? []).map(s => _mergeDatasetDiffs(diff, s)),
          },
        };
      }
      // Loaded paths go first: the InUse Editor's Undo acts on the last path in `diffs`,
      // which should stay the one the person edited.
      const { [datasetName]: _replaced, ...otherDiffs } = state.diffs; // eslint-disable-line no-unused-vars
      return {
        diffs: { [datasetName]: diff, ...otherDiffs },
        history: { ...state.history, [datasetName]: [] },
        dirty: { ...state.dirty, [datasetName]: false },
      };
    }
    case 'APPLY_EDIT': {
      const { datasetName, channel, entries, value } = action;
      const prevDatasetDiff = state.diffs[datasetName] ?? {};

      // Push snapshot before mutating
      const snapshot = _deepCopyDatasetDiff(prevDatasetDiff);
      const newHistory = {
        ...state.history,
        [datasetName]: [...(state.history[datasetName] ?? []), snapshot],
      };

      // Apply edits
      const newDatasetDiff = _deepCopyDatasetDiff(prevDatasetDiff);
      if (!newDatasetDiff[channel]) newDatasetDiff[channel] = new Map();
      const channelMap = newDatasetDiff[channel];

      for (const { soundingIndex, gateIndex } of entries) {
        if (!channelMap.has(gateIndex)) channelMap.set(gateIndex, new Map());
        const soundingMap = channelMap.get(gateIndex);
        if (value === undefined || value === null) {
          soundingMap.delete(soundingIndex);
        } else {
          soundingMap.set(soundingIndex, value);
        }
        if (soundingMap.size === 0) channelMap.delete(gateIndex);
      }

      return {
        diffs: { ...state.diffs, [datasetName]: newDatasetDiff },
        history: newHistory,
        dirty: { ...state.dirty, [datasetName]: true },
      };
    }
    case 'UNDO': {
      // Undo with nothing to undo changes nothing, so it leaves the path's flag alone.
      const { datasetName } = action;
      const history = state.history[datasetName] ?? [];
      if (history.length === 0) return state;
      const prevSnapshot = history[history.length - 1];
      return {
        diffs: { ...state.diffs, [datasetName]: prevSnapshot },
        history: { ...state.history, [datasetName]: history.slice(0, -1) },
        dirty: { ...state.dirty, [datasetName]: true },
      };
    }
    case 'CLEAR': {
      const { datasetName } = action;
      const { [datasetName]: _dropped, ...dirty } = state.dirty; // eslint-disable-line no-unused-vars
      return {
        diffs: { ...state.diffs, [datasetName]: {} },
        history: { ...state.history, [datasetName]: [] },
        dirty,
      };
    }
    case 'CLEAR_ALL':
      return { diffs: {}, history: {}, dirty: {} };
    default:
      return state;
  }
}

// The OLD single-file marker: both save-point libraries used to mark their manual-edit
// `diff` parameter with this URL media type (a whole-survey diff file). Kept so a version
// pinning an OLD environment still works (decision 4, backward compatibility).
const MANUAL_EDIT_MEDIA_TYPE = 'application/x-geophysics-xyz-model';

// The NEW marker (subplan 09, decision 5): the `diff` is a DATASET — one diff part per
// edited flightline — with its own distinct main mime type, separate from model/data, so a
// one-line edit re-keys only that line's fragment downstream. The edit dataset carries this
// as its `mime_type`; the `diff` param requires it via `x-target-mediatypes`.
export const XYZ_DIFF_MEDIA_TYPE = 'application/x-aarhusxyz-diff-msgpack';

// The `diff` schema of the step keyed `key` within the process type's `steps` schema, or
// null if `key` has no `diff`. `schema` is the process type's JSON schema, whose steps live
// at properties.steps.items.anyOf, one single-key object per step type
// { "<step key>": { properties: { diff, ... } } }.
function stepDiffSchema(schema, key) {
  const anyOf = schema?.properties?.steps?.items?.anyOf;
  if (!Array.isArray(anyOf)) return null;
  const alt = anyOf.find(a => a?.properties && key in a.properties);
  return alt?.properties[key]?.properties?.diff ?? null;
}

// Which save-point edit form a step's `diff` parameter declares, or null if it is not a
// save point: 'file' (OLD — a single whole-survey diff file, `x-url-media-type`) or
// 'dataset' (NEW — a parts dataset requiring the xyz-diff mime, `x-format: dataset`).
// The UI branches its edit flow on this (decision 4: old & new environments coexist).
export function savePointDiffForm(schema, key) {
  const diff = stepDiffSchema(schema, key);
  if (!diff) return null;
  if (diff['x-format'] === 'dataset') {
    const spec = diff['x-target-mediatypes'];
    const flat = Array.isArray(spec) ? spec.flat(Infinity) : [];
    return flat.includes(XYZ_DIFF_MEDIA_TYPE) ? 'dataset' : null;
  }
  if (diff['x-url-media-type'] === MANUAL_EDIT_MEDIA_TYPE) return 'file';
  return null;
}

// Whether the step keyed `key` is a save point: its `diff` parameter carries either the old
// single-file marker or the new xyz-diff dataset marker.
function stepIsSavePoint(schema, key) {
  return savePointDiffForm(schema, key) != null;
}

// A pipeline's save point for one dataset: the entry of `steps` whose `name` arg is that
// dataset and whose step type the schema marks a save point (a `diff` parameter carrying
// MANUAL_EDIT_MEDIA_TYPE). `steps` is swaggerspect's multi=True list of single-key objects
// { "<step key>": args }; the key differs per library, so the save-point test is on the
// schema, never the key. Returns { step, key, args }, or null when nothing matches, `steps`
// is not a list, or `schema` does not mark the step a save point.
export function saveIntermediateStep(steps, datasetName, schema) {
  if (!Array.isArray(steps)) return null;
  for (const step of steps) {
    const [key, args] = Object.entries(step ?? {})[0] ?? [];
    if (args && typeof args === 'object' && args.name === datasetName && stepIsSavePoint(schema, key)) {
      return { step, key, args };
    }
  }
  return null;
}

// The in-memory edit held in one saved diff, the inverse of buildDiffColumns: per
// InUse_<channel> layer, per gate column, each row that is not NaN becomes an edit of
// sounding apply_idx[row]. Returns { [channel]: Map<gateKey, Map<soundingIndex, 0|1>> }.
// Sounding indices are Numbers, as the lasso keys them (apply_idx may decode to BigInt);
// gates and channels with no edit are left out.
export function diffFromColumns(xyz) {
  const applyIdx = xyz.flightlines?.apply_idx ?? [];
  const datasetDiff = {};
  for (const [layer, gateMap] of Object.entries(xyz.layer_data ?? {})) {
    if (!layer.startsWith('InUse_')) continue;
    const channelMap = new Map();
    for (const [gateKey, col] of gateMap.entries()) {
      const soundingMap = new Map();
      for (let row = 0; row < col.length; row++) {
        const value = Number(col[row]);
        if (!Number.isNaN(value)) soundingMap.set(Number(applyIdx[row]), value);
      }
      if (soundingMap.size > 0) channelMap.set(gateKey, soundingMap);
    }
    if (channelMap.size > 0) datasetDiff[layer.slice('InUse_'.length)] = channelMap;
  }
  return datasetDiff;
}

// The parameters of the version a Save makes for one process, from all of its changed
// datasets. `edits` is [{ datasetName, diffUrl }]; diffUrl is a URL, or null for a save
// point whose edit the person emptied. A dataset with a save point gets that step's `diff`
// replaced, its other args and all other steps untouched. Any other dataset's URL is
// appended to the process-level `diff` list. The edited version's parameters are not
// modified.
export function editedParameters(editedVer, edits, schema) {
  const params = { ...editedVer.parameters };
  for (const { datasetName, diffUrl } of edits) {
    const point = saveIntermediateStep(params.steps, datasetName, schema);
    if (point) {
      params.steps = params.steps.map(s => s === point.step ? { [point.key]: { ...point.args, diff: diffUrl } } : s);
    } else {
      params.diff = appendDiff(params.diff, diffUrl);
    }
  }
  return params;
}

// The diffs of the version being built on, with the new round's URL added.
// `previous` is a list, a single URL (versions saved before diffs accumulated),
// or nothing. The input is not modified.
export function appendDiff(previous, url) {
  const earlier = Array.isArray(previous) ? previous : previous ? [previous] : [];
  return [...earlier, url];
}

// The createProcess request for the version a Save makes: the edited version re-run with
// this round's edits (`edits` as for editedParameters). It keeps the edited version's
// cluster, resources and deadline; left out, the server would use its defaults (first
// cluster, 1 CPU, 2 Gi, 1 h), and a large dataset re-run in 2 Gi runs out of memory.
// Fields the version does not have are left to those defaults; deadline_seconds may not
// be null, so it is then omitted.
export function editedVersionRequest(proc, editedVer, edits, schema) {
  const request = {
    id: proc.id,
    name: proc.name,
    type: editedVer.type,
    environment: { id: editedVer.environment?.id },
    params: editedParameters(editedVer, edits, schema),
    resource_requests: editedVer.resource_requests ?? null,
    cluster: editedVer.cluster?.id ? { id: editedVer.cluster.id } : null,
    // Carry the edited version's fan-out mode forward so a saved edit preserves it rather
    // than dropping to null (which would re-derive the type default) — plan 10 secondary fix.
    fragmentable: editedVer.fragmentable ?? null,
  };
  if (editedVer.deadline_seconds != null) request.deadline_seconds = editedVer.deadline_seconds;
  return request;
}

// Whether a Save on this output of `editedVer` would be replayed: the version has a save
// point for the dataset, or its process type's form declares a process-level `diff`.
// Edits saved anywhere else would create a version that re-runs without them.
// `processTypes` is an environment's process types, keyed by type name.
export function acceptsEdits(processTypes, editedVer, datasetName) {
  const schema = processTypes?.[editedVer?.type]?.schema;
  return saveIntermediateStep(editedVer?.parameters?.steps, datasetName, schema) != null
    || Boolean(schema?.properties?.diff);
}

// The columns of one saved diff: apply_idx, the sorted global sounding indices that carry
// an edit, and per channel one InUse column per gate holding the edit (1 or 0) or NaN.
// `datasetDiff` is { [channel]: Map<gateKey, Map<soundingIndex, 0|1>> }. Sounding indices
// are taken as Numbers: apply_idx is int64 on disk and decodes to BigInt, which cannot be
// sorted with (a, b) => a - b or stored in a Float32Array.
export function buildDiffColumns(datasetDiff) {
  const soundings = new Set();
  for (const channelMap of Object.values(datasetDiff)) {
    for (const soundingMap of channelMap.values()) {
      for (const si of soundingMap.keys()) soundings.add(Number(si));
    }
  }
  const applyIdx = [...soundings].sort((a, b) => a - b);
  const row = new Map(applyIdx.map((si, i) => [si, i]));

  const layerData = {};
  for (const [channel, channelMap] of Object.entries(datasetDiff)) {
    const gateMap = new Map();
    for (const [gateKey, soundingMap] of channelMap.entries()) {
      const col = new Float32Array(applyIdx.length).fill(NaN);
      for (const [si, val] of soundingMap.entries()) col[row.get(Number(si))] = val;
      gateMap.set(gateKey, col);
    }
    layerData[`InUse_${channel}`] = gateMap;
  }
  return { applyIdx, layerData };
}

// ── Per-line partition (subplan 09) ──────────────────────────────────────────
// An in-memory diff is keyed by GLOBAL sounding index (inUseEdits.globalSoundingIndex,
// through each part's apply_idx). To make it a parts dataset — one diff part per edited
// flightline, each with `apply_idx` positional WITHIN that part (decision 1) — it is split
// by line: for each edited sounding, find its part slug and its local row within that part.

// A global-index → { slug, local } lookup from each part's apply_idx (the global indices of
// that part's soundings, in part order). `partApplyIdx` is { [slug]: ArrayLike } from the
// edited (save-point output) dataset's parts; local is the position within the part.
export function globalToPartIndex(partApplyIdx) {
  const map = new Map();
  for (const [slug, applyIdx] of Object.entries(partApplyIdx)) {
    for (let local = 0; local < applyIdx.length; local++) {
      map.set(Number(applyIdx[local]), { slug, local });
    }
  }
  return map;
}

// Split a global-keyed in-memory diff into per-slug, LOCAL-keyed diffs (decision 1).
// `globalIndex` is globalToPartIndex(...). Returns { bySlug: { [slug]: datasetDiff }, dropped }
// where each per-slug datasetDiff is { [channel]: Map<gateKey, Map<localRow, 0|1>> }; a global
// index in no part lands in `dropped` (it should not happen — edits only touch real soundings).
export function partitionDiffByLine(datasetDiff, globalIndex) {
  const bySlug = {};
  const dropped = [];
  for (const [channel, channelMap] of Object.entries(datasetDiff)) {
    for (const [gateKey, soundingMap] of channelMap.entries()) {
      for (const [globalIdx, value] of soundingMap.entries()) {
        const loc = globalIndex.get(Number(globalIdx));
        if (!loc) { dropped.push(Number(globalIdx)); continue; }
        const ds = bySlug[loc.slug] ?? (bySlug[loc.slug] = {});
        const cm = ds[channel] ?? (ds[channel] = new Map());
        let sm = cm.get(gateKey);
        if (!sm) { sm = new Map(); cm.set(gateKey, sm); }
        sm.set(loc.local, value);
      }
    }
  }
  return { bySlug, dropped };
}

// The inverse: merge per-line LOCAL-keyed diffs (each from diffFromColumns of a diff part)
// into one GLOBAL-keyed in-memory diff, remapping each part's local rows to global via that
// part's apply_idx. `perLine` is { [slug]: datasetDiff (local-keyed) }, `partApplyIdx` is
// { [slug]: ArrayLike } from the edited dataset's parts. Used to load a saved parts-dataset
// edit back into the editor.
export function mergePerLineDiffs(perLine, partApplyIdx) {
  const out = {};
  for (const [slug, localDiff] of Object.entries(perLine)) {
    const applyIdx = partApplyIdx[slug];
    for (const [channel, channelMap] of Object.entries(localDiff)) {
      let cm = out[channel];
      if (!cm) { cm = new Map(); out[channel] = cm; }
      for (const [gateKey, soundingMap] of channelMap.entries()) {
        let sm = cm.get(gateKey);
        if (!sm) { sm = new Map(); cm.set(gateKey, sm); }
        for (const [local, value] of soundingMap.entries()) {
          sm.set(applyIdx ? Number(applyIdx[local]) : Number(local), value);
        }
      }
    }
  }
  return out;
}

// Deep equality of two datasetDiffs ({ [channel]: Map<gateKey, Map<index, 0|1>> }). Used to
// decide whether a line's edit is UNCHANGED from the previous edit dataset — if so its prior
// part URL is reused (link), so the line's fragment is not re-keyed (chaining / reuse).
export function datasetDiffEqual(a, b) {
  const ca = Object.keys(a), cb = Object.keys(b);
  if (ca.length !== cb.length) return false;
  for (const channel of ca) {
    const ma = a[channel], mb = b[channel];
    if (!mb || ma.size !== mb.size) return false;
    for (const [gateKey, sa] of ma.entries()) {
      const sb = mb.get(gateKey);
      if (!sb || sa.size !== sb.size) return false;
      for (const [index, value] of sa.entries()) {
        if (sb.get(index) !== value) return false;
      }
    }
  }
  return true;
}

// ── Per-line edit dataset build/load (subplan 09) ─────────────────────────────
// Co-located with the per-line partition above, and dependency-injected (loadDataset, XYZ,
// uploadFile, createDataset) so they are unit-testable without the browser-only api.js module.
// The slug for a line-less (single-flightline) survey's single whole-survey part: the input
// has no flightline parts, so fan-out collapses to one `root` fragment and _narrow_params looks
// the diff up under this key (backend `part_path`/part sentinel). See cleanup plan §5.2.
const ROOT_PART = 'root';

// Each part's apply_idx (the global sounding indices of its soundings, in part order) for
// the parts needed to cover `editedGlobals`, scanning the edited (save-point output) dataset's
// parts and stopping once every edited global is located. Returns { [slug]: apply_idx }.
async function partApplyIdxForEdits(datasetObj, editedGlobals) {
  const remaining = new Set(editedGlobals);
  const partApplyIdx = {};
  for (const slug of datasetObj.getParts()) {
    if (remaining.size === 0) break;
    const xyz = await datasetObj.fetchData(slug);
    const applyIdx = xyz?.flightlines?.apply_idx;
    if (!applyIdx) continue;
    let covers = false;
    for (let i = 0; i < applyIdx.length; i++) {
      if (remaining.delete(Number(applyIdx[i]))) covers = true;
    }
    if (covers) partApplyIdx[slug] = applyIdx;
  }
  return partApplyIdx;
}

// The previous edit dataset's parts, for chaining: { [slug]: { url, diff } } where `url` is
// that line's prior diff part URL and `diff` its LOCAL-keyed content (for an unchanged check
// so the prior URL can be carried forward — link). Empty when there is no previous edit.
async function loadPrevEditParts(prevInfoUrl, projectId, getDataset, XYZ) {
  if (!prevInfoUrl) return {};
  // Resolve via the metadata endpoint (to_dict) rather than fetching the raw info.json:
  // the on-disk manifest holds storage-form (s3://) URLs the browser can't fetch (see
  // docs/bugs/stored-manifests-leak-blob-storage-urls.md). Reading them raw here used to
  // throw into the catch below, leaving every prior line's diff `{}`, so no line ever
  // compared equal and reuse (link, don't copy) was silently defeated.
  const diffId = datasetIdFromFileUrl(prevInfoUrl);
  if (!diffId) return {};
  let diffMeta;
  try { diffMeta = await getDataset(diffId, projectId); } catch { return {}; }
  const parts = diffMeta?.parts?.parts || {};
  const out = {};
  for (const [slug, meta] of Object.entries(parts)) {
    const url = meta?.files?.[XYZ_DIFF_MEDIA_TYPE];
    if (!url) continue;
    let diff = {};
    try { diff = diffFromColumns(await XYZ.fromURL(url)); } catch { diff = {}; }
    out[slug] = { url, diff };
  }
  return out;
}

// Build and register the per-line edit dataset for one save-point output, returning its
// info.json URL to set as the step's `diff` — or null when the edit is empty (revert to a
// pure save point). Reuses unchanged lines' prior part URLs (link), uploads changed/new
// lines, omits reverted ones; chains off the previous edit dataset.
export async function buildPerLineEditDataset({ editedVer, datasetName, datasetDiff, prevInfoUrl, projectId, loadDataset, getDataset, XYZ, uploadFile, createDataset }) {
  const outUrl = editedVer.outputs?.[datasetName];
  const datasetId = datasetIdFromRefUrl(outUrl);
  if (!datasetId) throw new Error(`could not resolve the dataset id of "${datasetName}"`);
  const datasetObj = await loadDataset(datasetId, projectId);

  const editedGlobals = new Set();
  for (const channelMap of Object.values(datasetDiff))
    for (const soundingMap of channelMap.values())
      for (const g of soundingMap.keys()) editedGlobals.add(Number(g));
  if (editedGlobals.size === 0) return null;  // emptied → remove the step's edit

  // A line-less survey (single-flightline / no flightline parts) has nothing to split by: the
  // whole survey is ONE `root` part, with apply_idx = the global sounding indices directly
  // (global == local for a one-part survey). Build a single-part edit dataset so fan-out yields
  // one fragment — the dataset-diff path stays uniform, no second edit code path (§5.2).
  let bySlug;
  if (datasetObj.getParts().length === 0) {
    bySlug = { [ROOT_PART]: datasetDiff };
  } else {
    const partApplyIdx = await partApplyIdxForEdits(datasetObj, editedGlobals);
    const part = partitionDiffByLine(datasetDiff, globalToPartIndex(partApplyIdx));
    if (part.dropped.length) console.warn(`inUse save: ${part.dropped.length} edited sounding(s) matched no flightline part; skipped`);
    bySlug = part.bySlug;
    if (Object.keys(bySlug).length === 0) return null;
  }

  const prev = await loadPrevEditParts(prevInfoUrl, projectId, getDataset, XYZ);

  const partsOut = {};
  for (const [slug, lineDiff] of Object.entries(bySlug)) {
    const prior = prev[slug];
    if (prior && datasetDiffEqual(lineDiff, prior.diff)) {
      // Unchanged line → link: carry the prior URL verbatim (same bytes ⇒ same URL ⇒ the
      // line's fragment links to the prior result instead of recomputing).
      partsOut[slug] = { files: { [XYZ_DIFF_MEDIA_TYPE]: prior.url } };
      continue;
    }
    // New or changed line → build its diff against its part (apply_idx positional within the
    // part, decision 1) and upload it as a fresh, write-once URL.
    const { applyIdx, layerData } = buildDiffColumns(lineDiff);
    const diffXyz = XYZ.fromData({
      flightlines: { apply_idx: Float32Array.from(applyIdx) },
      layer_data: layerData,
      model_info: { diff_dummy: NaN },
    });
    const file = new File([diffXyz.dump()], `inuse_diff_${datasetName}_${slug}.msgpack`,
      { type: XYZ_DIFF_MEDIA_TYPE });
    const up = await uploadFile(file, null, projectId);
    partsOut[slug] = { files: { [XYZ_DIFF_MEDIA_TYPE]: up.url } };
  }

  const created = await createDataset({
    dataset_name: `inuse_edit_${datasetName}`,
    mime_type: XYZ_DIFF_MEDIA_TYPE,
    parts: { files: {}, parts: partsOut },
  }, projectId);
  return created.info_url;
}

// Load a saved per-line edit dataset back into one global-keyed in-memory diff for the editor:
// each part's LOCAL-keyed diff is remapped to global via the edited dataset's part apply_idx
// (the inverse of the save partition). A line-less survey's single `root` part has no part
// apply_idx, so its local rows stay as-is (global == local).
export async function loadPerLineEdit({ infoUrl, editedVer, datasetName, projectId, loadDataset, getDataset, XYZ }) {
  // Resolve the diff dataset through the metadata endpoint (to_dict), NOT by fetching the
  // raw info.json: the on-disk manifest stores storage-form (s3://) part URLs that the
  // browser cannot fetch (and that must never reach a client at all — see
  // docs/bugs/stored-manifests-leak-blob-storage-urls.md). to_dict is the one path that
  // translates them to /files/ HTTP URLs.
  const diffId = datasetIdFromFileUrl(infoUrl);
  if (!diffId) throw new Error(`could not resolve the diff dataset id from ${infoUrl}`);
  const diffMeta = await getDataset(diffId, projectId);
  const parts = diffMeta?.parts?.parts || {};
  const slugs = Object.keys(parts);
  if (slugs.length === 0) return {};

  const datasetId = datasetIdFromRefUrl(editedVer.outputs?.[datasetName]);
  const datasetObj = datasetId ? await loadDataset(datasetId, projectId) : null;

  const perLine = {};
  const partApplyIdx = {};
  for (const slug of slugs) {
    const url = parts[slug]?.files?.[XYZ_DIFF_MEDIA_TYPE];
    if (!url) continue;
    perLine[slug] = diffFromColumns(await XYZ.fromURL(url));
    if (datasetObj) {
      const partXyz = await datasetObj.fetchData(slug);
      const ai = partXyz?.flightlines?.apply_idx;
      if (ai) partApplyIdx[slug] = ai;
    }
  }
  return mergePerLineDiffs(perLine, partApplyIdx);
}
