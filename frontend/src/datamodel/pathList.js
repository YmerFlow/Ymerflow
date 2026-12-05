// A reference field (dataset / process-version / column path) holds either a bare
// string (legacy, a single alternative) or an array of strings (ordered alternatives
// tried in order — the first that resolves against the current process wins). These
// helpers convert between the two shapes and pick the winning alternative. A single
// alternative stays stored as the bare string it is today (no array churn in the JSON).
import { resolveDatasetPath, resolveProcessPath } from './processRef';
import { encodeSeg } from './datasetPath';

// Any stored value → the list of its alternatives. '' / null / undefined → [].
export function asList(value) {
  if (value === '' || value == null) return [];
  return Array.isArray(value) ? value : [value];
}

// The persisted shape for a list: '' when empty, the bare string when single, else the
// array. Keeps a one-alternative field byte-for-byte identical to today's JSON.
export function normalizeOut(list) {
  if (!list || list.length === 0) return '';
  return list.length === 1 ? list[0] : list;
}

// The first alternative that resolves (as a dataset/column path or a process-version
// path) against the current process, or undefined when none do. The single source of
// truth for "which alternative wins".
//
// Resolution is structural, with one metadata-aware refinement: for a whole-dataset
// reference (`opts.format === 'datasetPath'`) a trailing path segment is a *part* name,
// and `resolveDatasetPath` parks any un-descendable segment there without checking it
// exists (because '.' also separates parts). So a bogus path like
// `current.input_data.processed_data` would otherwise "resolve" to the input dataset with
// a non-existent `processed_data` part and mask a valid later alternative. When an
// `opts.datasetParts(datasetId) -> [partName]` lookup is supplied, we reject such an
// alternative whose part tail is not a real part of the resolved dataset (part names come
// from metadata — no data load). Columns (expression mode) can't be verified without
// loading, so they stay purely structural; an unknown dataset (metadata not loaded yet)
// is accepted since we can't disprove it.
export function chooseResolved(value, activeProcess, processes, opts = {}) {
  const { format, datasetParts } = opts;
  for (const e of asList(value)) {
    const dr = resolveDatasetPath(e, activeProcess, processes);
    if (dr) {
      if (format === 'datasetPath' && datasetParts && dr.datasetId) {
        const tail = String(e).split('.').slice(dr.consumed);
        if (tail.length) {
          const parts = datasetParts(dr.datasetId);
          if (parts && !parts.some(p => encodeSeg(p) === tail[0])) continue; // bogus part → try next
        }
      }
      return e;
    }
    if (resolveProcessPath(e, activeProcess, processes)) return e;
  }
  return undefined;
}
