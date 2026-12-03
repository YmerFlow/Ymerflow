import { describe, expect, it } from 'vitest';
import { clearSavedElevationRange } from './modelDepth.js';

describe('clearSavedElevationRange', () => {
  // A 1D model pane saved while it drew elevation: a range of 1250 to 2500 m on its y axis,
  // written back by gladly with the kind's own label.
  const saved = {
    layers: [{ SoundingResistivityPlot: { dataset: 'current.model' } }],
    axes: {
      xaxis_bottom: { min: 1, max: 5000, quantity_kind: 'resistivity' },
      yaxis_left: { min: 1250, max: 2500, quantity_kind: 'elevation_m', label: 'Elevation (m)', titleVisible: true },
    },
  };

  it('marks the layer as depth and clears its vertical range once', () => {
    const out = clearSavedElevationRange(saved, 'Elevation (m)');
    expect(out.layers[0].SoundingResistivityPlot.y_axis).toBe('depth');
    expect(out.axes.yaxis_left).toEqual({ titleVisible: true });
    expect(out.axes.xaxis_bottom).toBe(saved.axes.xaxis_bottom);   // the other axis is kept
    // Run again on its own output: nothing more to do.
    expect(clearSavedElevationRange(out, 'Elevation (m)')).toBe(out);
  });

  it('keeps a typed title', () => {
    const typed = { ...saved, axes: { yaxis_left: { min: 1250, max: 2500, label: 'Model' } } };
    expect(clearSavedElevationRange(typed, 'Elevation (m)').axes.yaxis_left).toEqual({ label: 'Model' });
  });

  it('clears the axis the layer is on', () => {
    const right = {
      layers: [{ SoundingResistivityPlot: { dataset: 'current.model', yAxis: 'yaxis_right' } }],
      axes: { yaxis_left: { min: 0, max: 1 }, yaxis_right: { min: 1250, max: 2500 } },
    };
    const out = clearSavedElevationRange(right, 'Elevation (m)');
    expect(out.axes).toEqual({ yaxis_left: { min: 0, max: 1 }, yaxis_right: {} });
  });

  it('leaves a layer that chose its axis, and other layer types, alone', () => {
    const chosen = {
      layers: [
        { SoundingResistivityPlot: { dataset: 'current.model', y_axis: 'elevation' } },
        { ResistivityCurtain: { dataset: 'current.model' } },
      ],
      axes: { yaxis_left: { min: 1250, max: 2500 } },
    };
    expect(clearSavedElevationRange(chosen, 'Elevation (m)')).toBe(chosen);
  });
});
