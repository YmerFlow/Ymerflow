import { describe, expect, it } from 'vitest';
import { resolveProcessPath, resolveDatasetPath, relativeDatasetPathFromCurrent } from './processRef';

// A small completed chain: import → process → inversion.
//   import   v1  outputs { raw }
//   process  v1  input data ← import.raw,  outputs { processed }
//   inv      v1  input model ← process.processed,  outputs { smooth_model }
// Plus a process with a dotted name/dataset to exercise encodeSeg (dots → commas).
const importV = { version: 1, state: 'done', outputs: { raw: 'u/raw-id' }, dependencies: [] };
const procV = {
  version: 1, state: 'done', outputs: { processed: 'u/processed-id' },
  dependencies: [{ source_process_id: 'import', source_process_version: 1, source_dataset_name: 'raw', target_param_name: 'data' }],
};
const invV = {
  version: 1, state: 'done', outputs: { smooth_model: 'u/smooth-id' },
  dependencies: [{ source_process_id: 'proc', source_process_version: 1, source_dataset_name: 'processed', target_param_name: 'model' }],
};
const importProc = { id: 'import', name: 'Import', versions: [importV] };
const procProc = { id: 'proc', name: 'Process', versions: [procV] };
const invProc = { id: 'inv', name: 'INV (ar 1.0)', versions: [invV] };
const processes = [importProc, procProc, invProc];
const active = { processId: 'inv', version: 1 };

describe('resolveProcessPath', () => {
  it('resolves the current base', () => {
    expect(resolveProcessPath('current', active, processes).versionObj).toBe(invV);
  });

  it('resolves a named <proc>.<ver> base with encoded name', () => {
    expect(resolveProcessPath('INV (ar 1,0).1', null, processes).versionObj).toBe(invV);
  });

  it('descends one input hop to its producer', () => {
    expect(resolveProcessPath('current.model', active, processes).versionObj).toBe(procV);
  });

  it('descends two input hops', () => {
    expect(resolveProcessPath('current.model.data', active, processes).versionObj).toBe(importV);
  });

  it('is null for an output segment (not a process path)', () => {
    expect(resolveProcessPath('current.smooth_model', active, processes)).toBe(null);
  });

  it('is null for an unknown segment', () => {
    expect(resolveProcessPath('current.nope', active, processes)).toBe(null);
  });
});

describe('resolveDatasetPath', () => {
  it('resolves current.<output> (today behavior)', () => {
    const r = resolveDatasetPath('current.smooth_model', active, processes);
    expect(r.versionObj).toBe(invV);
    expect(r.datasetName).toBe('smooth_model');
    expect(r.datasetId).toBe('smooth-id');
    expect(r.consumed).toBe(2);
  });

  it('resolves <proc>.<ver>.<output> with encoded name', () => {
    const r = resolveDatasetPath('Process.1.processed', null, processes);
    expect(r.versionObj).toBe(procV);
    expect(r.datasetName).toBe('processed');
    expect(r.consumed).toBe(3);
  });

  it('resolves an input terminal to the upstream source dataset', () => {
    const r = resolveDatasetPath('current.model', active, processes);
    expect(r.versionObj).toBe(procV);
    expect(r.datasetName).toBe('processed');
    expect(r.datasetId).toBe('processed-id');
    expect(r.consumed).toBe(2);
  });

  it('resolves input.output two hops upstream', () => {
    const r = resolveDatasetPath('current.model.data', active, processes);
    expect(r.versionObj).toBe(importV);  // process.data ← import.raw
    expect(r.datasetName).toBe('raw');
    expect(r.consumed).toBe(3);
  });

  it('is null for an unresolvable segment', () => {
    expect(resolveDatasetPath('current.nope', active, processes)).toBe(null);
  });

  it('is null when a version in the walk is not done', () => {
    const running = { ...procV, state: 'running' };
    const procs2 = [importProc, { ...procProc, versions: [running] }, invProc];
    expect(resolveDatasetPath('current.model', active, procs2)).toBe(null);
  });

  it('output wins over an input of the same name (collision)', () => {
    // A version whose dataset "data" is both an output and an input.
    const collideV = {
      version: 1, state: 'done', outputs: { data: 'u/out-data-id' },
      dependencies: [{ source_process_id: 'import', source_process_version: 1, source_dataset_name: 'raw', target_param_name: 'data' }],
    };
    const procs2 = [importProc, { id: 'c', name: 'C', versions: [collideV] }];
    const r = resolveDatasetPath('C.1.data', null, procs2);
    expect(r.versionObj).toBe(collideV);  // the output, not the upstream import
    expect(r.datasetId).toBe('out-data-id');
  });

  it('lookahead: a part/column of an input terminal stays a tail, not a descend', () => {
    // process.data ← import.raw; import.raw has no child "flightlines", so
    // current.model.data.flightlines keeps flightlines as a column tail of raw.
    const r = resolveDatasetPath('current.model.data.flightlines', active, processes);
    expect(r.versionObj).toBe(importV);
    expect(r.datasetName).toBe('raw');
    expect(r.consumed).toBe(3);  // current.model.data ; flightlines is the tail at index 3
  });
});

describe('relativeDatasetPathFromCurrent', () => {
  it('returns current.<out> for the active version itself (zero hop)', () => {
    expect(relativeDatasetPathFromCurrent(active, processes, 'inv', 1, 'smooth_model')).toBe('current.smooth_model');
  });

  it('walks one hop upstream', () => {
    expect(relativeDatasetPathFromCurrent(active, processes, 'proc', 1, 'processed')).toBe('current.model.processed');
  });

  it('walks two hops upstream', () => {
    expect(relativeDatasetPathFromCurrent(active, processes, 'import', 1, 'raw')).toBe('current.model.data.raw');
  });

  it('is null when the target is unreachable', () => {
    const lone = { id: 'x', name: 'X', versions: [{ version: 1, state: 'done', outputs: { o: 'u/o' }, dependencies: [] }] };
    expect(relativeDatasetPathFromCurrent(active, [...processes, lone], 'x', 1, 'o')).toBe(null);
  });
});
