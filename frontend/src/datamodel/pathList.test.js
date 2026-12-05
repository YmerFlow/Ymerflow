import { describe, expect, it } from 'vitest';
import { asList, normalizeOut, chooseResolved } from './pathList';

// Reuse the small completed chain shape from processRef.test.js.
const importV = { version: 1, state: 'done', outputs: { raw: 'u/raw-id' }, dependencies: [] };
const procV = {
  version: 1, state: 'done', outputs: { processed: 'u/processed-id' },
  dependencies: [{ source_process_id: 'import', source_process_version: 1, source_dataset_name: 'raw', target_param_name: 'data' }],
};
const processes = [
  { id: 'import', name: 'Import', versions: [importV] },
  { id: 'proc', name: 'Process', versions: [procV] },
];
const active = { processId: 'proc', version: 1 };

describe('asList', () => {
  it('wraps nothing to []', () => {
    expect(asList('')).toEqual([]);
    expect(asList(null)).toEqual([]);
    expect(asList(undefined)).toEqual([]);
  });
  it('wraps a bare string to a single-element list', () => {
    expect(asList('current.data')).toEqual(['current.data']);
  });
  it('passes an array through', () => {
    expect(asList(['a', 'b'])).toEqual(['a', 'b']);
  });
});

describe('normalizeOut', () => {
  it('collapses empty to ""', () => { expect(normalizeOut([])).toBe(''); });
  it('collapses single to the bare string', () => { expect(normalizeOut(['x'])).toBe('x'); });
  it('keeps multiple as an array', () => { expect(normalizeOut(['x', 'y'])).toEqual(['x', 'y']); });
});

describe('chooseResolved', () => {
  it('returns the single resolving string unchanged', () => {
    expect(chooseResolved('current.processed', active, processes)).toBe('current.processed');
  });
  it('picks the first resolving alternative', () => {
    // current.nope does not resolve; current.processed does.
    expect(chooseResolved(['current.nope', 'current.processed'], active, processes)).toBe('current.processed');
  });
  it('resolves a process-version alternative too', () => {
    expect(chooseResolved(['Import.1'], active, processes)).toBe('Import.1');
  });
  it('is undefined when none resolve', () => {
    expect(chooseResolved(['current.nope', 'also.nope'], active, processes)).toBeUndefined();
    expect(chooseResolved('', active, processes)).toBeUndefined();
  });

  // Metadata-aware part-tail check (datasetPath only). 'current.data.processed' resolves
  // structurally to the import's `raw` with a bogus `processed` part tail (because '.' also
  // separates parts); 'current.processed' is the proc's own output with no tail.
  describe('datasetPath part-tail fallback', () => {
    // raw-id (import output) really has a part 'lineA' — not 'processed'.
    const datasetParts = (id) => (id === 'raw-id' ? ['lineA'] : ['lineA']);

    it('without datasetParts, the greedy structural resolve wins (masks the fallback)', () => {
      expect(chooseResolved(['current.data.processed', 'current.processed'], active, processes, { format: 'datasetPath' }))
        .toBe('current.data.processed');
    });

    it('with datasetParts, a bogus part tail is rejected and the fallback is chosen', () => {
      expect(chooseResolved(['current.data.processed', 'current.processed'], active, processes, { format: 'datasetPath', datasetParts }))
        .toBe('current.processed');
    });

    it('a real part tail still resolves (not rejected)', () => {
      expect(chooseResolved(['current.data.lineA'], active, processes, { format: 'datasetPath', datasetParts }))
        .toBe('current.data.lineA');
    });

    it('column mode keeps the tail structural (no part rejection)', () => {
      // Same bogus tail, but as a column reference it is not a part — left structural.
      expect(chooseResolved(['current.data.processed'], active, processes, { format: 'expression', datasetParts }))
        .toBe('current.data.processed');
    });
  });
});
