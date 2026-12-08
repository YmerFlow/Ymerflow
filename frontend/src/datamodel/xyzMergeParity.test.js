import { describe, expect, it } from 'vitest';
import XYZ from './libaarhusxyz';
import fixture from './__fixtures__/xyzMergeParity.json';

// Cleanup plan §5.3 — JS↔Python XYZ-merge parity.
//
// `join` (backend) merges parts with the PYTHON libaarhusxyz.XYZ(*xyzs) (pd.concat); the
// frontend assembles a whole-survey view with the JS XYZ merge (`_mergeXYZObjects`, invoked by
// `new XYZ(a, b, …)`). Subplan 02 fixed a latent bug there (the non-typed `Line` column). This
// pins the two merges to ONE golden fixture so they can never silently diverge on real data:
// `__fixtures__/xyzMergeParity.json` holds the inputs AND the expected merged DATA columns,
// computed once by the real Python merge (see the generator / the Python-side assertion in
// backend/test_xyz_merge_parity.py). Both sides assert their merge equals this golden.
//
// Scope: the measured DATA (flightlines data columns + layer_data), where the contract is
// identical — ordered concatenation with NaN-filled column/layer unions. The JS-recomputed
// `Line` column and model_info bookkeeping (flightline_mapping, num_flightlines) are
// intentionally JS-only and out of scope; the fixture inputs carry no `Line`, so none is added.

function toXYZ(spec) {
  const flightlines = {};
  for (const [k, v] of Object.entries(spec.flightlines)) flightlines[k] = Float64Array.from(v);
  const layer_data = {};
  for (const [name, cols] of Object.entries(spec.layer_data)) {
    const m = {};
    for (const [idx, v] of Object.entries(cols)) m[idx] = Float64Array.from(v);
    layer_data[name] = m;
  }
  return XYZ.fromData({ flightlines, layer_data, model_info: { ...spec.model_info } });
}

// Expected value `null` means NaN (JSON cannot carry NaN).
function expectColumn(actual, expected) {
  expect(actual).toBeDefined();
  expect(actual.length).toBe(expected.length);
  for (let i = 0; i < expected.length; i++) {
    if (expected[i] === null) expect(Number.isNaN(actual[i])).toBe(true);
    else expect(actual[i]).toBeCloseTo(expected[i], 12);
  }
}

describe('XYZ merge parity (JS _mergeXYZObjects ≈ Python pd.concat)', () => {
  it('matches the Python-golden merge on all flightline data columns (union + NaN fill, in order)', () => {
    const merged = new XYZ(...fixture.inputs.map(toXYZ));
    for (const [col, expected] of Object.entries(fixture.expected.flightlines)) {
      expectColumn(merged.flightlines[col], expected);
    }
  });

  it('matches the Python-golden merge on all layer_data layers (union + NaN fill, in order)', () => {
    const merged = new XYZ(...fixture.inputs.map(toXYZ));
    for (const [name, cols] of Object.entries(fixture.expected.layer_data)) {
      const map = merged.layer_data[name];
      expect(map).toBeDefined();
      for (const [idx, expected] of Object.entries(cols)) {
        expectColumn(map.get(Number(idx)), expected);
      }
    }
  });
});
