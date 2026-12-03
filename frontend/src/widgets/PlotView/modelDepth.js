// The 1D model plot (SoundingResistivityPlot) draws depth below ground unless its layer says
// y_axis: 'elevation'. A pane saved before that was drawn against elevation and may carry a saved
// elevation range, for example 1250 to 2500 m, which shows nothing on a depth axis, and a title
// written for elevation ("Elevation [m]"). So a layer with no y_axis gets its vertical axis's
// saved range and title cleared once, as the pane loads, and is marked y_axis: 'depth', so the
// clear never happens again; the pane then opens on the depth window under the depth title, and
// the change goes out with the workspace's next save.

/**
 * Mark 1D model layers with no `y_axis` as depth and clear their vertical axis's saved range.
 *
 * Parameters
 * ----------
 * config : object
 *     A PlotView config (`layers`, `axes`).
 *
 * Returns
 * -------
 * object
 *     `config` itself when no layer lacks `y_axis`, else a copy with those layers set to
 *     `y_axis: 'depth'` and their axes stripped of `min`, `max`, `quantity_kind` and `label`.
 *     The title goes too: until now that axis could only show elevation, so any title on it,
 *     typed or copied by gladly from the kind, was written for elevation. The visibility
 *     toggles stay.
 */
export function clearSavedElevationRange(config) {
  let axes = config?.axes ?? {};
  let changed = false;
  const layers = (config?.layers ?? []).map(spec => {
    const [type, params] = Object.entries(spec ?? {}).find(([, v]) => v != null) ?? [];
    if (type !== 'SoundingResistivityPlot' || params.y_axis != null) return spec;
    changed = true;
    // Clear the saved range of this layer's vertical axis, and what else belonged to elevation.
    const slot = params.yAxis ?? 'yaxis_left';
    if (axes[slot]) {
      const { min: _min, max: _max, quantity_kind: _kind, label: _label, ...kept } = axes[slot];
      axes = { ...axes, [slot]: kept };
    }
    return { [type]: { ...params, y_axis: 'depth' } };
  });
  return changed ? { ...config, layers, axes } : config;
}
