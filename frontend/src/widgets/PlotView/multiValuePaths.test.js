import { describe, expect, it, vi } from 'vitest';

// Layer schemas: Chan has a datasetPath reference field `dataset` plus a non-reference
// array `gates`; Plain has no reference field.
vi.mock('gladly-plot', () => {
  const schemas = {
    Chan: {
      properties: {
        dataset: { type: 'string', 'x-format': 'datasetPath' },
        channel: { type: 'string' },
        gates: { type: 'array' },
      },
    },
    Plain: { properties: { color: { type: 'string' } } },
  };
  return { getLayerType: (name) => ({ schema: () => schemas[name] }) };
});

import { referenceFieldNames, collapseConfigRefs, reexpandRefs } from './multiValuePaths';

// A chain where current.processed resolves but current.nope does not.
const procV = {
  version: 1, state: 'done', outputs: { processed: 'u/processed-id' },
  dependencies: [],
};
const processes = [{ id: 'proc', name: 'Process', versions: [procV] }];
const active = { processId: 'proc', version: 1 };

describe('referenceFieldNames', () => {
  it('finds reference fields by x-format and skips the rest', () => {
    expect(referenceFieldNames({
      properties: {
        a: { 'x-format': 'datasetPath' },
        b: { 'x-format': 'processVersion' },
        c: { 'x-format': 'expression' },
        d: { 'x-format': 'currentSounding' },
        e: { type: 'string' },
      },
    })).toEqual(['a', 'b', 'c']);
  });
});

describe('collapseConfigRefs', () => {
  it('collapses an array to the first resolving alternative', () => {
    const cfg = { layers: [{ Chan: { dataset: ['current.nope', 'current.processed'], channel: 'Ch01' } }] };
    const out = collapseConfigRefs(cfg, active, processes);
    expect(out.layers[0].Chan.dataset).toBe('current.processed');
  });

  it('omits the param entirely when none resolve', () => {
    const cfg = { layers: [{ Chan: { dataset: ['current.nope', 'also.nope'], channel: 'Ch01' } }] };
    const out = collapseConfigRefs(cfg, active, processes);
    expect('dataset' in out.layers[0].Chan).toBe(false);
    expect(out.layers[0].Chan.channel).toBe('Ch01');
  });

  it('leaves a non-reference array param untouched', () => {
    const cfg = { layers: [{ Chan: { dataset: 'current.processed', gates: [1, 2, 3] } }] };
    const out = collapseConfigRefs(cfg, active, processes);
    expect(out).toBe(cfg);                       // nothing to collapse → same ref
    expect(out.layers[0].Chan.gates).toEqual([1, 2, 3]);
  });

  it('passes a legacy single-string reference through unchanged', () => {
    const cfg = { layers: [{ Chan: { dataset: 'current.processed', channel: 'Ch01' } }] };
    expect(collapseConfigRefs(cfg, active, processes)).toBe(cfg);
  });

  it('ignores a layer with no reference field', () => {
    const cfg = { layers: [{ Plain: { color: 'red' } }] };
    expect(collapseConfigRefs(cfg, active, processes)).toBe(cfg);
  });

  it('forwards datasetParts so a datasetPath with a bogus part tail falls through', () => {
    // current.processed.boguspart resolves to the `processed` output with a `boguspart`
    // part tail; the dataset has no such part, so the fallback current.processed wins.
    const datasetParts = () => ['realpart'];
    const cfg = { layers: [{ Chan: { dataset: ['current.processed.boguspart', 'current.processed'], channel: 'Ch01' } }] };
    const out = collapseConfigRefs(cfg, active, processes, datasetParts);
    expect(out.layers[0].Chan.dataset).toBe('current.processed');
  });
});

describe('reexpandRefs', () => {
  it('restores the raw array over gladly\'s collapsed string', () => {
    const raw = { layers: [{ Chan: { dataset: ['current.nope', 'current.processed'], channel: 'Ch01' } }] };
    const gladly = { layers: [{ Chan: { dataset: 'current.processed', channel: 'Ch01', axis: 'x' } }] };
    const out = reexpandRefs(gladly, raw);
    expect(out.layers[0].Chan.dataset).toEqual(['current.nope', 'current.processed']);
    expect(out.layers[0].Chan.axis).toBe('x');   // gladly default preserved
  });

  it('restores a param gladly dropped (collapse omitted it)', () => {
    const raw = { layers: [{ Chan: { dataset: ['current.nope'], channel: 'Ch01' } }] };
    const gladly = { layers: [{ Chan: { channel: 'Ch01' } }] };
    expect(reexpandRefs(gladly, raw).layers[0].Chan.dataset).toEqual(['current.nope']);
  });

  it('is a no-op when the reference already matches', () => {
    const raw = { layers: [{ Chan: { dataset: 'current.processed' } }] };
    const gladly = { layers: [{ Chan: { dataset: 'current.processed' } }] };
    expect(reexpandRefs(gladly, raw)).toBe(gladly);
  });
});
