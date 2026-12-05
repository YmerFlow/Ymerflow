// Pinned datasets: a layer parameter names a dataset of some process version, as opposed to
// "current.<dsName>…" which is the active process's own output for the part selected in the top
// bar. A reference walks the process dependency graph (docs/plans/plotview-dataset-path-graph-walk.md):
//   "<procName>.<version>.<dsName>"      — an output of an explicitly-named version
//   "current.<input>"                    — the dataset fed into the current version as <input>
//   "current.<input>.<output>"           — an output of the version that produced that input
//   …any number of input hops, then a terminal dataset, then an optional [part][.col…] tail.
// resolveDatasetPath (datamodel/processRef.js) turns such a reference into a concrete version +
// dataset and tells us `consumed`, the number of leading segments forming the process-path +
// terminal dataset; the segment just past it is the part/column tail handled below.
//
// A reference field may hold a single path string (as described here) or an ordered array of
// alternatives tried in order (see datamodel/pathList.js); each alternative can be flipped
// between its pinned-absolute and relative (current.*) forms with the combobox's inline pin
// toggle. PlotView collapses that array to its first-resolving alternative before any of this
// code runs (widgets/PlotView/multiValuePaths.js), so everything below still sees one string.
//
// A part's name is its line's name, so by default a pinned path follows the selected line: it
// shows the pinned dataset's part with the selected part's name, or every part when "all" is
// selected. With no such part the panel stays empty and says so. A tail segment that names one
// of the dataset's parts pins that part instead, whatever is selected; any other tail segment is
// a column of the followed part. The selected sounding is a plain row index into the current
// dataset; a pinned layer indexes its own dataset at that same row (soundingMatch.js).
import { DataGroup } from 'gladly-plot';
import { loadDataset } from '../../datamodel/dataset';
import { encodeSeg } from '../../datamodel/datasetPath';
import { resolveDatasetPath } from '../../datamodel/processRef';

// The selected part that stands for every part: the pinned dataset loads every part too.
export const ALL_PARTS = 'all';

// The dataset-path prefix (the `consumed` leading segments) of each pinned dataset the layers
// reference → the set of tail segments its paths carry (null for a path that ends at the
// dataset). The active version's own output addressed directly as "current.<ds>" is skipped —
// that data is already loaded by the active-version fetch; any deeper walk or explicit
// <proc>.<ver>.<ds> is pinned and loaded here.
function pinnedDatasetPaths(layers, activeProcess, processes) {
  const paths = new Map();
  for (const layer of layers || []) {
    if (!layer || typeof layer !== 'object') continue;
    for (const params of Object.values(layer)) {
      if (!params || typeof params !== 'object') continue;
      for (const val of Object.values(params)) {
        if (typeof val !== 'string') continue;
        const r = resolveDatasetPath(val, activeProcess, processes);
        if (!r) continue;
        const segs = val.split('.');
        if (segs[0] === 'current' && r.consumed === 2
            && r.process?.id === activeProcess?.processId && r.version === activeProcess?.version) continue;
        const dsPath = segs.slice(0, r.consumed).join('.');
        if (!paths.has(dsPath)) paths.set(dsPath, new Set());
        paths.get(dsPath).add(segs[r.consumed] ?? null);
      }
    }
  }
  return paths;
}

// The id of the dataset a (possibly graph-walking) dataset-path prefix names, if there is one.
function pinnedDatasetId(dsPath, activeProcess, processes) {
  return resolveDatasetPath(dsPath, activeProcess, processes)?.datasetId;
}

// Load each pinned part the layers reference that `loaded` (a Map of entries) does not hold yet:
// every fixed part a path names, and the part named `selectedPart` for paths that follow the
// line. Each calls onLoaded(key, { path, part, dsObj, rawData }), where `path` is where the data
// sits in the plot data and `part` the selected part it follows (undefined for a fixed part), or
// onLoaded(key, { path, part, message }) when the dataset has no such part. The returned
// promise settles once all have.
export function loadPinnedData(layers, processes, activeProcess, projectId, selectedPart, loaded, onLoaded) {
  const loads = [];
  for (const [dsPath, tailSegs] of pinnedDatasetPaths(layers, activeProcess, processes)) {
    const dsId = pinnedDatasetId(dsPath, activeProcess, processes);
    if (!dsId) continue;
    loads.push(loadDataset(dsId, projectId).then(meta => {
      // Part names are encoded in paths like any other segment — match in encoded space.
      const parts = meta.getParts();
      const partSegs = new Set(parts.map(encodeSeg));
      // `path` is the full address data sits at (dsPath, plus the fixed part segment); addPinnedData
      // nests from dsPath + partSeg, so it carries both.
      const wanted = parts.filter(p => tailSegs.has(encodeSeg(p)))
        .map(p => ({ key: `${dsPath}.${encodeSeg(p)}`, path: `${dsPath}.${encodeSeg(p)}`, dsPath, partSeg: encodeSeg(p), name: p }));
      if ([...tailSegs].some(s => !partSegs.has(s))) {
        const found = selectedPart === ALL_PARTS || parts.includes(selectedPart);
        wanted.push({ key: JSON.stringify([dsPath, selectedPart]), path: dsPath, dsPath, partSeg: undefined, part: selectedPart,
          name: found ? selectedPart : undefined });
      }
      return Promise.all(wanted.filter(w => !loaded.has(w.key)).map(async ({ key, path, dsPath, partSeg, part, name }) => {
        if (name === undefined) return onLoaded(key, { path, dsPath, partSeg, part, message: `${dsPath} has no part ${part}.` });
        // One Dataset object per part: it serves gladly the columns of the part it fetched last.
        const dsObj = await loadDataset(dsId, projectId);
        return onLoaded(key, { path, dsPath, partSeg, part, dsObj, rawData: await dsObj.fetchData(name) });
      }));
    }).catch(err => console.warn(`Failed to lazily load ${dsPath}:`, err)));
  }
  return Promise.all(loads);
}

// The loaded entries to show while `selectedPart` is selected: fixed parts, and followed parts loaded for it.
export function pinnedEntries(loaded, selectedPart) {
  return [...loaded.values()].filter(e => e.part === undefined || e.part === selectedPart);
}

// gladly's view of one pinned dataset: "<part>.<col>" reads that fixed part, any other column
// the followed part.
class PinnedGroup extends DataGroup {
  constructor() { super({}); this.followed = undefined; }
  columns() { return [...(this.followed?.columns() ?? []), ...super.columns()]; }
  getData(col) { return this._resolve(col) ? super.getData(col) : this.followed?.getData(col); }
  getQuantityKind(col) { return this._resolve(col) ? super.getQuantityKind(col) : this.followed?.getQuantityKind(col); }
  getDomain(col) { return this._resolve(col) ? super.getDomain(col) : this.followed?.getDomain?.(col); }
}

// Put the entries into the plot data at their paths: raw data as own properties, which custom
// layers read with resolveDataPath, and Dataset objects in the _children chain, which gladly's
// built-in layers read. A fixed part sits under its dataset, beside the followed part's data.
export function addPinnedData(dataForPlot, entries) {
  for (const { dsPath, partSeg, dsObj, rawData } of entries) {
    if (!dsObj) continue;   // no part to show: the panel says why
    // Nest at the full encoded dataset-path prefix (any number of segments, e.g.
    // ["current","in"] or ["proc","1","ds"]); resolveDataPath reads it back unchanged.
    const segs = dsPath.split('.');
    const dsName = segs[segs.length - 1];
    let raws = dataForPlot, group = dataForPlot;
    for (const s of segs.slice(0, -1)) {
      raws = (raws[s] ??= {});
      group = (group._children[s] ??= new DataGroup({}));
    }
    const node = (group._children[dsName] ??= new PinnedGroup());
    if (partSeg === undefined) {
      // Wrapped, so fixed parts can sit on the followed part without changing the loaded data.
      raws[dsName] = Object.assign(Object.create(rawData), raws[dsName]);
      node.followed = dsObj;
    } else {
      (raws[dsName] ??= {})[partSeg] = rawData;
      node._children[partSeg] = dsObj;
    }
  }
}
