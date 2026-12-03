import { describe, expect, it, vi } from 'vitest';

// reconcileAxes is pure; the module only imports gladly for the helpers around it.
vi.mock('gladly-plot', () => ({
  getAxisQuantityKind: (name) => ({ label: name }),
  getLayerType: () => undefined,
}));
import { reconcileAxes } from './axisKinds.js';

const kindLabel = (kind) => ({ epsg_3857_y: 'EPSG:3857 Y', xdist_m: 'Distance (m)' }[kind] ?? kind);

describe('reconcileAxes', () => {
  it('keeps a typed title and the toggles when the kind changed, and drops the old range', () => {
    // A build without data stamped the map kind; with data the axis is the altitude column.
    const axes = {
      yaxis_left: {
        label: 'Tx altitude [m above ground]', scale: 'linear', min: 0, max: 70,
        quantity_kind: 'epsg_3857_y', titleVisible: true, visible: true,
      },
    };
    const out = reconcileAxes(axes, { yaxis_left: 'tx_altitude_m' }, kindLabel);
    expect(out.yaxis_left).toEqual({ label: 'Tx altitude [m above ground]', titleVisible: true, visible: true });
    expect(axes.yaxis_left.min).toBe(0);   // the input is not changed
  });

  it("drops a title that is only the old kind's own label", () => {
    const axes = { yaxis_left: { label: 'EPSG:3857 Y', quantity_kind: 'epsg_3857_y', min: 1, max: 2 } };
    expect(reconcileAxes(axes, { yaxis_left: 'tx_altitude_m' }, kindLabel).yaxis_left).toEqual({});
  });

  it('leaves an entry alone when the kind is the same, absent, or not resolved', () => {
    const axes = {
      xaxis_bottom: { label: 'Distance along line [m]', quantity_kind: 'xdist_m', min: 0, max: 9 },
      yaxis_left:   { label: 'Tx altitude', min: 0, max: 70 },
      yaxis_right:  { label: 'PLNI', quantity_kind: 'power_line_noise' },
    };
    const out = reconcileAxes(axes, { xaxis_bottom: 'xdist_m', yaxis_left: 'tx_altitude_m' }, kindLabel);
    expect(out).toBe(axes);
  });
});
