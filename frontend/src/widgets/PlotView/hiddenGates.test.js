import { describe, expect, it, vi } from 'vitest';
import {
  formatGateList, gatesWithoutInUse, gexDefaultHiddenGates, hiddenGateKeys, parseGateList, withLayoutConfigs,
} from './hiddenGates.js';

describe('parseGateList', () => {
  it('reads keys and inclusive ranges', () => {
    expect(parseGateList('0-2, 7')).toEqual([0, 1, 2, 7]);
  });

  it('accepts spaces, semicolons and spaces around a dash', () => {
    expect(parseGateList(' 3 ;1  0 - 1 ')).toEqual([0, 1, 3]);
  });

  it('reads a reversed range low to high and drops repeats', () => {
    expect(parseGateList('5-3, 4')).toEqual([3, 4, 5]);
  });

  it('gives nothing for an empty or missing list', () => {
    expect(parseGateList('')).toEqual([]);
    expect(parseGateList(undefined)).toEqual([]);
  });

  it('skips a token that is not a key or a range, with a warning', () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    expect(parseGateList('1, x, 2-, 4')).toEqual([1, 4]);
    expect(warn).toHaveBeenCalledTimes(2);
    warn.mockRestore();
  });
});

describe('formatGateList', () => {
  it('joins consecutive keys into ranges', () => {
    expect(formatGateList([7, 0, 2, 1])).toBe('0-2, 7');
    expect(formatGateList([3, 4, 9])).toBe('3-4, 9');
  });

  it('gives an empty string for no keys', () => {
    expect(formatGateList([])).toBe('');
  });

  it('round-trips through parseGateList', () => {
    const keys = [0, 1, 2, 5, 9, 10, 11, 20];
    expect(parseGateList(formatGateList(keys))).toEqual(keys);
  });
});

describe('gexDefaultHiddenGates', () => {
  const system = {
    Channel1: { NoGates: 28, RemoveInitialGates: 7 },
    Channel2: { NoGates: 37, RemoveInitialGates: '3' },
  };

  it('hides gate keys 0 to RemoveInitialGates - 1 of the channel', () => {
    expect(gexDefaultHiddenGates(system, 'Ch01')).toEqual([0, 1, 2, 3, 4, 5, 6]);
    expect(gexDefaultHiddenGates(system, 'Ch02')).toEqual([0, 1, 2]);
  });

  it('hides nothing without a GEX, the channel or RemoveInitialGates', () => {
    expect(gexDefaultHiddenGates(undefined, 'Ch01')).toEqual([]);
    expect(gexDefaultHiddenGates({}, 'Ch01')).toEqual([]);
    expect(gexDefaultHiddenGates({ Channel1: { NoGates: 28 } }, 'Ch01')).toEqual([]);
    expect(gexDefaultHiddenGates({ Channel1: { RemoveInitialGates: 0 } }, 'Ch01')).toEqual([]);
  });
});

describe('hiddenGateKeys', () => {
  const dataset = { system: { Channel1: { RemoveInitialGates: 2 } } };

  it('uses the GEX default when the layer has no hidden_gates', () => {
    expect([...hiddenGateKeys({ channel: 'Ch01' }, dataset)]).toEqual([0, 1]);
    expect([...hiddenGateKeys({}, dataset)]).toEqual([0, 1]);
  });

  it("uses the layer's own list when set, an empty one hiding nothing", () => {
    expect([...hiddenGateKeys({ channel: 'Ch01', hidden_gates: '5' }, dataset)]).toEqual([5]);
    expect([...hiddenGateKeys({ channel: 'Ch01', hidden_gates: '' }, dataset)]).toEqual([]);
  });
});

describe('gatesWithoutInUse', () => {
  // Three gates over three soundings: gate 0 is never in use, gate 1 in use at one sounding,
  // gate 2 has no InUse column. The part is soundings 10-12 of the survey (apply_idx).
  const dataset = {
    flightlines: { apply_idx: [10, 11, 12] },
    layer_data: {
      Gate_Ch01: new Map([[0, [1, 2, 3]], [1, [1, 2, 3]], [2, [1, 2, 3]]]),
      InUse_Ch01: new Map([[0, [0, 0, 0]], [1, [0, 1, 0]]]),
    },
  };

  it('finds the gates with no sounding in use', () => {
    expect([...gatesWithoutInUse(dataset, 'Ch01', null)]).toEqual([0]);
  });

  it('counts pending edits, keyed by global sounding index', () => {
    // Enable gate 0 at survey sounding 11; disable gate 1 at survey sounding 11.
    const diff = new Map([[0, new Map([[11, 1]])], [1, new Map([[11, 0]])]]);
    expect([...gatesWithoutInUse(dataset, 'Ch01', diff)]).toEqual([1]);
  });

  it('finds none without InUse flags or without the channel', () => {
    expect([...gatesWithoutInUse(dataset, 'Ch02', null)]).toEqual([]);
    expect([...gatesWithoutInUse(undefined, 'Ch01', null)]).toEqual([]);
  });
});

describe('withLayoutConfigs', () => {
  // Two plot panes side by side in a grid, as in a workspace with a profile and a sounding plot.
  const tree = {
    id: 'root', widget: 'HorizontalSplit', children: [
      { id: 'grid', widget: 'Grid', children: [
        { id: 'profile', widget: 'PlotView', layoutConfig: { layers: [1] } },
        { id: 'sounding', widget: 'PlotView', layoutConfig: { layers: [2] } },
      ] },
      { id: 'editor', widget: 'InUseEditor' },
    ],
  };

  it('replaces the configs of several panes in one new tree', () => {
    const out = withLayoutConfigs(tree, new Map([['profile', { layers: ['a'] }], ['sounding', { layers: ['b'] }]]));
    expect(out.children[0].children.map(n => n.layoutConfig)).toEqual([{ layers: ['a'] }, { layers: ['b'] }]);
    expect(out.children[1]).toBe(tree.children[1]);           // an untouched branch keeps its identity
    expect(tree.children[0].children[0].layoutConfig).toEqual({ layers: [1] });   // the input is not changed
  });

  it('returns the same tree when no id matches', () => {
    expect(withLayoutConfigs(tree, new Map([['other', {}]]))).toBe(tree);
  });
});
