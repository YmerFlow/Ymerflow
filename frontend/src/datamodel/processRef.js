// Resolve a process/version reference string to concrete objects.
//
// A process/version reference is the 2-segment analogue of the 3-segment dataset
// path used by PlotView:
//   - "current"              → the active process/version from ProcessContext.activeProcess
//   - "<procName>.<version>" → a specific process (matched by name) and numeric version
//
// Returns { processId, version, process, versionObj } or null when the reference
// cannot be resolved (no active process, or a stale/removed reference).
//
// Beyond this flat base, references may walk the process dependency graph — the
// same adjacency the Flow view draws (docs/plans/plotview-dataset-path-graph-walk.md).
// A reference is a *process path* (base + input-descend steps) followed by a terminal
// dataset (and, for columns, a column tail):
//   current.in          → the version that produced the current version's input `in`
//   current.in.out      → output `out` of that upstream version
//   <proc>.<ver>.in.out → same, from an explicitly-named base
// An input segment is matched against encodeSeg(dep.target_param_name) over the
// version's `dependencies`; an output against encodeSeg(k) over its `outputs`.
// resolveProcessPath / resolveDatasetPath implement this; resolveProcessRef is the
// unchanged base-only helper (callers that never walk still use it).
import { encodeSeg } from './datasetPath';
import { datasetIdFromRefUrl } from './datasetUrl';

export function resolveProcessRef(value, activeProcess, processes) {
  let processId, version;
  if (!value || value === 'current') {
    if (!activeProcess) return null;
    ({ processId, version } = activeProcess);
  } else {
    // procName segment is encoded — match back in encoded space.
    const [procName, verStr] = value.split('.');
    const proc = (processes || []).find(p => encodeSeg(p.name) === procName);
    if (!proc) return null;
    processId = proc.id;
    version = parseInt(verStr, 10);
  }
  const process = (processes || []).find(p => p.id === processId);
  const versionObj = process?.versions?.find(v => v.version === version);
  return { processId, version, process, versionObj };
}

// ── Graph walk ────────────────────────────────────────────────────────────────

function byIdMap(processes) {
  return new Map((processes || []).map(p => [p.id, p]));
}

// Encoded input name → dependency entry (first wins, as the Flow view dedupes a
// node's input handles by target_param_name).
function inputDeps(versionObj) {
  const m = new Map();
  for (const dep of versionObj?.dependencies || []) {
    const key = encodeSeg(dep.target_param_name);
    if (!m.has(key)) m.set(key, dep);
  }
  return m;
}

// The real output key whose encoding equals `seg`, or null.
function outputKey(versionObj, seg) {
  return Object.keys(versionObj?.outputs || {}).find(k => encodeSeg(k) === seg) ?? null;
}

// The producing version a dependency points at, or null when it is missing or has
// not completed (we never resolve a path through a non-`done` upstream version).
function producerVersion(byId, dep) {
  const process = byId.get(dep.source_process_id);
  const versionObj = process?.versions?.find(v => v.version === dep.source_process_version);
  if (!process || !versionObj || versionObj.state !== 'done') return null;
  return { process, versionObj };
}

// Consume the base of an encoded segment list: "current" (1 segment, the active
// version) or "<procName>.<version>" (2 segments). Returns { process, versionObj,
// idx } with idx the first segment past the base, or null.
function consumeBase(segments, activeProcess, processes, byId) {
  if (segments[0] === 'current') {
    if (!activeProcess) return null;
    const process = byId.get(activeProcess.processId);
    const versionObj = process?.versions?.find(v => v.version === activeProcess.version);
    if (!process || !versionObj) return null;
    return { process, versionObj, idx: 1 };
  }
  const process = (processes || []).find(p => encodeSeg(p.name) === segments[0]);
  const versionObj = process?.versions?.find(v => v.version === parseInt(segments[1], 10));
  if (!process || !versionObj) return null;
  return { process, versionObj, idx: 2 };
}

// Resolve a *process path* — base + input-descend steps — to the version it names.
// Every segment past the base must be an input of the running version (we step to
// that input's producer); an output segment or a dangling non-input segment makes
// the whole value not a process path (→ null). The output namespace wins on a
// name that is both (collision rule). Returns { processId, version, process,
// versionObj } or null.
export function resolveProcessPath(value, activeProcess, processes) {
  const byId = byIdMap(processes);
  const segments = String(value ?? '').split('.');
  const base = consumeBase(segments, activeProcess, processes, byId);
  if (!base) return null;
  let cur = { process: base.process, versionObj: base.versionObj };
  for (let i = base.idx; i < segments.length; i++) {
    const seg = segments[i];
    if (outputKey(cur.versionObj, seg) != null) return null; // output can't be descended through
    const dep = inputDeps(cur.versionObj).get(seg);
    if (!dep) return null;
    const prod = producerVersion(byId, dep);
    if (!prod) return null;
    cur = prod;
  }
  return { processId: cur.process.id, version: cur.versionObj.version, process: cur.process, versionObj: cur.versionObj };
}

function datasetResult(cur, datasetName, url, consumed) {
  return {
    process: cur.process,
    version: cur.versionObj.version,
    versionObj: cur.versionObj,
    datasetName,
    datasetId: datasetIdFromRefUrl(url) ?? undefined,
    consumed,
  };
}

// Resolve a reference to its terminal dataset. Walks the process path, then applies
// the greedy terminal + one-segment-lookahead rule:
//   - a segment matching an output → terminal output dataset (walking stops);
//   - a segment matching an input →
//       · last segment → terminal input dataset = the upstream source dataset
//         (resolve to the producer's output source_dataset_name);
//       · followed by `next` → descend into the producer iff `next` names an
//         output/input of it; otherwise the input is the terminal and `next…` is
//         its part/column tail.
// Returns { process, versionObj, datasetName, datasetId, consumed } — consumed is
// the number of leading segments forming the process-path + terminal dataset, so
// the caller knows where the part/column tail begins — or null.
export function resolveDatasetPath(value, activeProcess, processes) {
  const byId = byIdMap(processes);
  const segments = String(value ?? '').split('.');
  const base = consumeBase(segments, activeProcess, processes, byId);
  if (!base) return null;
  let cur = { process: base.process, versionObj: base.versionObj };
  let i = base.idx;
  for (;;) {
    const seg = segments[i];
    if (seg === undefined) return null; // process path with no terminal dataset
    const outKey = outputKey(cur.versionObj, seg); // output namespace wins (collision rule)
    if (outKey != null) {
      return datasetResult(cur, outKey, cur.versionObj.outputs[outKey], i + 1);
    }
    const dep = inputDeps(cur.versionObj).get(seg);
    if (!dep) return null;
    const prod = producerVersion(byId, dep);
    const next = segments[i + 1];
    if (next !== undefined && prod &&
        (outputKey(prod.versionObj, next) != null || inputDeps(prod.versionObj).has(next))) {
      cur = prod; i += 1; continue; // descend one hop upstream
    }
    if (!prod) return null;
    return datasetResult(prod, dep.source_dataset_name, prod.versionObj.outputs?.[dep.source_dataset_name], i + 1);
  }
}

// The walk children of a version, in encoded space, for building completions:
//   outputs — { seg (encoded name), realName, url } terminal datasets (never descended)
//   inputs  — { seg (encoded target_param_name), producer: {process,versionObj}|null,
//              sourceDatasetName, url } — the producer is the done upstream version to descend
//              into (null if missing/not done); the terminal input dataset is its
//              `sourceDatasetName` output (at `url`).
export function versionChildren(versionObj, processes) {
  const byId = byIdMap(processes);
  const outputs = Object.entries(versionObj?.outputs || {}).map(([realName, url]) => ({ seg: encodeSeg(realName), realName, url }));
  const inputs = [];
  for (const [seg, dep] of inputDeps(versionObj)) {
    const producer = producerVersion(byId, dep);
    inputs.push({ seg, producer, sourceDatasetName: dep.source_dataset_name, url: producer?.versionObj?.outputs?.[dep.source_dataset_name] });
  }
  return { outputs, inputs };
}

// The inverse of resolveProcessPath: the shortest "current.<in>…" process path that
// resolves to the given (targetProcessId, targetVersion), or null when that version is
// unreachable from the active version along the input graph. A BFS over the same
// dependency edges in reverse — each dep of version V is an edge
// V --encodeSeg(target_param_name)--> producer — traversing only `done` versions.
// Zero hop (the active version itself) is the bare "current".
export function relativeProcessPathFromCurrent(activeProcess, processes, targetProcessId, targetVersion) {
  if (!activeProcess) return null;
  const byId = byIdMap(processes);
  const startProc = byId.get(activeProcess.processId);
  const startVer = startProc?.versions?.find(v => v.version === activeProcess.version);
  if (!startVer) return null;
  const build = segs => ['current', ...segs].join('.');
  if (activeProcess.processId === targetProcessId && activeProcess.version === targetVersion) {
    return build([]);
  }
  const visited = new Set([`${activeProcess.processId}:${activeProcess.version}`]);
  let frontier = [{ versionObj: startVer, segs: [] }];
  while (frontier.length) {
    const nextFrontier = [];
    for (const { versionObj, segs } of frontier) {
      for (const dep of versionObj.dependencies || []) {
        const prod = producerVersion(byId, dep);
        if (!prod) continue;
        const key = `${prod.process.id}:${prod.versionObj.version}`;
        if (visited.has(key)) continue;
        const segs2 = [...segs, encodeSeg(dep.target_param_name)];
        if (prod.process.id === targetProcessId && prod.versionObj.version === targetVersion) {
          return build(segs2);
        }
        visited.add(key);
        nextFrontier.push({ versionObj: prod.versionObj, segs: segs2 });
      }
    }
    frontier = nextFrontier;
  }
  return null;
}

// The inverse of resolveDatasetPath: the shortest "current.<in>…<out>" string that
// resolves to the given (targetProcessId, targetVersion) output, or null when that
// version is unreachable. The process-path prefix is relativeProcessPathFromCurrent;
// `encodedOutputName` is the already-encoded output segment appended to it.
export function relativeDatasetPathFromCurrent(activeProcess, processes, targetProcessId, targetVersion, encodedOutputName) {
  const base = relativeProcessPathFromCurrent(activeProcess, processes, targetProcessId, targetVersion);
  return base == null ? null : `${base}.${encodedOutputName}`;
}

// ── Pin / unpin a single path ───────────────────────────────────────────────────
//
// Convert one committed reference entry between its pinned-absolute and relative
// (current.*) forms, preserving any part/column tail. `mode` ('process' vs
// 'dataset'/'column') disambiguates an input-chain value that resolves both ways:
// in process mode it names the producer version, otherwise its terminal dataset.
// Each returns null when the transform does not apply (value unresolvable, or — for
// unpin — the target version is unreachable from current), which disables the toggle.

// The pinned-absolute form: "<proc>.<ver>" (process mode) or
// "<proc>.<ver>.<ds>[.<tail>]" (dataset/column mode).
export function toPinnedPath(value, activeProcess, processes, mode) {
  if (mode === 'process') {
    const pp = resolveProcessPath(value, activeProcess, processes);
    return pp ? `${encodeSeg(pp.process.name)}.${pp.version}` : null;
  }
  const dp = resolveDatasetPath(value, activeProcess, processes);
  if (!dp) return null;
  const tail = String(value).split('.').slice(dp.consumed);
  const head = `${encodeSeg(dp.process.name)}.${dp.version}.${encodeSeg(dp.datasetName)}`;
  return tail.length ? `${head}.${tail.join('.')}` : head;
}

// The relative "current.*" form, the inverse of toPinnedPath.
export function toRelativePath(value, activeProcess, processes, mode) {
  if (mode === 'process') {
    const pp = resolveProcessPath(value, activeProcess, processes);
    return pp ? relativeProcessPathFromCurrent(activeProcess, processes, pp.processId, pp.version) : null;
  }
  const dp = resolveDatasetPath(value, activeProcess, processes);
  if (!dp) return null;
  const rel = relativeDatasetPathFromCurrent(activeProcess, processes, dp.process.id, dp.version, encodeSeg(dp.datasetName));
  if (rel == null) return null;
  const tail = String(value).split('.').slice(dp.consumed);
  return tail.length ? `${rel}.${tail.join('.')}` : rel;
}
