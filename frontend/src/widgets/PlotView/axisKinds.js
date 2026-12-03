// Keep typed axis titles when an axis's quantity kind changes.
//
// gladly stores each spatial axis's quantity kind in the axis config (`axes.<slot>.quantity_kind`,
// written by getConfig() with the kind's own label and scale spread in) and, on the next
// rebuild, drops the whole entry when the layers now give that axis another kind. That clears a
// stale range, but it also clears a typed title. A pane built before its data has arrived gets
// fallback kinds (FlightlinePlot falls back to the map kinds), so the next build with the data
// dropped the pane's typed titles, and they showed as dataset paths. A column that gains a
// quantity kind (see dataset.js) does the same once.
//
// reconcileAxes() runs before gladly does: on a changed kind it keeps what the user chose, a
// typed title and the visibility toggles, and drops the rest as gladly would.

import { getAxisQuantityKind, getLayerType, getRegisteredLayerTypes } from 'gladly-plot';

// Axis keys that are the user's choice and mean the same for any quantity kind.
const KEPT_KEYS = ['visible', 'tickLabelsVisible', 'titleVisible'];

/**
 * Reconcile stored axis entries with the quantity kinds the layers give the axes now.
 *
 * Parameters
 * ----------
 * axes : object
 *     The config's `axes`, keyed by slot (`xaxis_bottom`, ...) or quantity kind.
 * slotKinds : object
 *     The quantity kind each spatial slot gets from the layers now, `{ slot: kind }`.
 * kindLabel : function(string) -> string
 *     The registered label of a quantity kind, to tell a typed title from one getConfig()
 *     copied from the kind's own definition.
 *
 * Returns
 * -------
 * object
 *     `axes` unchanged when no stored kind differs; otherwise a copy where each such entry
 *     holds only its typed title (when it differs from the old kind's label) and its
 *     visibility toggles.
 */
export function reconcileAxes(axes, slotKinds, kindLabel) {
  let out = axes;
  for (const [slot, kind] of Object.entries(slotKinds)) {
    const stored = axes?.[slot];
    if (stored?.quantity_kind == null || kind == null || stored.quantity_kind === kind) continue;
    // The kind changed: keep the user's choices, drop the old kind's range, scale and label.
    const kept = {};
    for (const key of KEPT_KEYS) if (key in stored) kept[key] = stored[key];
    if (stored.label != null && stored.label !== kindLabel(stored.quantity_kind)) kept.label = stored.label;
    if (out === axes) out = { ...axes };
    out[slot] = kept;
  }
  return out;
}

/**
 * The quantity kind each spatial slot gets from a config's layers, as gladly assigns them.
 *
 * The first layer to put a kind on a slot sets it; gladly skips a later layer that clashes.
 *
 * Parameters
 * ----------
 * layers : object[]
 *     The config's layer specs, `{ LayerTypeName: parameters }`.
 * data : DataGroup
 *     The data the plot is updated with, for layers whose kind depends on a column.
 *
 * Returns
 * -------
 * object
 *     `{ slot: kind }` for every slot a layer resolves.
 */
export function layerSlotKinds(layers, data) {
  const kinds = {};
  // getLayerType() throws for a type that is not registered (a saved layer of a retired type);
  // gladly reports and skips such a layer itself, so it is skipped here too.
  const registered = new Set(getRegisteredLayerTypes());
  for (const spec of layers ?? []) {
    const [type, params] = Object.entries(spec ?? {}).find(([, v]) => v != null) ?? [];
    if (!registered.has(type)) continue;
    let ac;
    try {
      ac = getLayerType(type).resolveAxisConfig(params, data);
    } catch (e) {
      // gladly reports the same failure when it builds the layer; leave its axes to gladly.
      console.error(`[PlotView] could not resolve the axes of layer ${type}:`, e);
      continue;
    }
    for (const [slot, kind] of [[ac.xAxis, ac.xAxisQuantityKind], [ac.yAxis, ac.yAxisQuantityKind], [ac.zAxis, ac.zAxisQuantityKind]]) {
      if (slot && kind != null && !(slot in kinds)) kinds[slot] = kind;
    }
  }
  return kinds;
}

/**
 * A config whose axis entries are reconciled with its layers (see reconcileAxes).
 *
 * Parameters
 * ----------
 * config : object
 *     A PlotView config, as handed to plot.update().
 * data : DataGroup
 *     The data it is updated with.
 *
 * Returns
 * -------
 * object
 *     `config` itself when nothing changes, else a copy with new `axes`.
 */
export function keepTypedAxisTitles(config, data) {
  if (!config?.axes) return config;
  const axes = reconcileAxes(config.axes, layerSlotKinds(config.layers, data), kind => getAxisQuantityKind(kind).label);
  return axes === config.axes ? config : { ...config, axes };
}
