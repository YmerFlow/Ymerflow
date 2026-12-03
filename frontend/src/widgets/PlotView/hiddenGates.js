// Hidden gates of the gate layers (ChannelPlot, GateAnomalyPlot, SoundingPlot): which gates a
// pane leaves out of view. Hiding is view-only: the data and its in-use flags are untouched.
// Gates are numbered by gate key, the same index as in the GEX, so gate 0 is the first gate
// everywhere (see docs/plans/plotview-gates-and-axis-colors.md, A4).
//
// A layer's `hidden_gates` parameter is a gate list such as "0-2, 7". When the parameter is
// absent the layer hides the gates its dataset's GEX declares unusable, so a new workspace
// hides a low moment's turn-off gates with nothing set. An empty string hides nothing.

import { getFrom, getKeys } from './colorUtils.js';
import { globalSoundingIndex, soundingState } from './inUseEdits.js';

// The layer types that draw gates and take `hidden_gates`.
export const GATE_LAYER_TYPES = ['ChannelPlot', 'GateAnomalyPlot', 'SoundingPlot'];

/**
 * Parse a gate list into gate keys.
 *
 * Parameters
 * ----------
 * text : string
 *     Gate keys and inclusive ranges, separated by commas or spaces, e.g. "0-2, 7".
 *     A reversed range ("5-3") counts as the same range. Tokens that are not a gate key
 *     or a range are skipped with a warning.
 *
 * Returns
 * -------
 * number[]
 *     The gate keys, sorted and without repeats.
 */
export function parseGateList(text) {
  const keys = new Set();
  // Close up spaces around a dash so "0 - 2" reads as one range, then split on commas,
  // semicolons and spaces.
  const tokens = String(text ?? '').replace(/\s*-\s*/g, '-').split(/[\s,;]+/).filter(Boolean);
  for (const token of tokens) {
    const m = token.match(/^(\d+)(?:-(\d+))?$/);
    if (!m) {
      console.warn(`[hidden_gates] "${token}" is not a gate key or a range of them; skipped`);
      continue;
    }
    // A single key is a range of one; a reversed range is read low to high.
    const a = Number(m[1]);
    const b = m[2] != null ? Number(m[2]) : a;
    for (let k = Math.min(a, b); k <= Math.max(a, b); k++) keys.add(k);
  }
  return [...keys].sort((x, y) => x - y);
}

/**
 * Write gate keys as a compact gate list, the reverse of parseGateList.
 *
 * Parameters
 * ----------
 * keys : Iterable<number>
 *     Gate keys, in any order, repeats allowed.
 *
 * Returns
 * -------
 * string
 *     Runs of consecutive keys as ranges, e.g. [7, 0, 1, 2] gives "0-2, 7"; "" for no keys.
 */
export function formatGateList(keys) {
  const sorted = [...new Set([...keys].map(Number))].sort((x, y) => x - y);
  const parts = [];
  for (let i = 0; i < sorted.length; i++) {
    // Walk to the end of this run of consecutive keys.
    let j = i;
    while (j + 1 < sorted.length && sorted[j + 1] === sorted[j] + 1) j++;
    parts.push(j > i ? `${sorted[i]}-${sorted[j]}` : `${sorted[i]}`);
    i = j;
  }
  return parts.join(', ');
}

/**
 * The gates the GEX declares unusable for one channel.
 *
 * These are the first `RemoveInitialGates` gates of the channel, the gates in the transmitter
 * turn-off, which the processing turns off when it joins a survey to its GEX. They are counted
 * from the same origin as `NoGates`: gate keys 0 to RemoveInitialGates - 1.
 *
 * Parameters
 * ----------
 * system : object or undefined
 *     The dataset's GEX (`dataset.system`), with a `Channel<n>` section per channel.
 * channel : string
 *     The layer's channel, "Ch01" for `Channel1`, "Ch02" for `Channel2`.
 *
 * Returns
 * -------
 * number[]
 *     The gate keys to hide; empty without a GEX, without that channel, or without
 *     `RemoveInitialGates`.
 */
export function gexDefaultHiddenGates(system, channel) {
  // "Ch01" → 1, the GEX's Channel1.
  const n = Number(String(channel ?? '').replace(/^Ch/i, ''));
  const count = parseInt(system?.[`Channel${n}`]?.RemoveInitialGates, 10);
  if (!Number.isFinite(count) || count <= 0) return [];
  return Array.from({ length: count }, (_, k) => k);
}

/**
 * The gate keys a gate layer hides: its own `hidden_gates` when set, else the GEX default.
 *
 * Parameters
 * ----------
 * parameters : object
 *     The layer's parameters (`hidden_gates`, `channel`).
 * dataset : object or undefined
 *     The layer's dataset, whose `system` holds the GEX.
 *
 * Returns
 * -------
 * Set<number>
 *     The hidden gate keys.
 */
export function hiddenGateKeys(parameters, dataset) {
  if (parameters?.hidden_gates != null) return new Set(parseGateList(parameters.hidden_gates));
  return new Set(gexDefaultHiddenGates(dataset?.system, parameters?.channel || 'Ch01'));
}

/**
 * The gates with no in-use sounding in the part, pending edits included.
 *
 * The right-click menu greys these gates' labels, so a moment's unused early gates are easy
 * to find.
 *
 * Parameters
 * ----------
 * dataset : object or undefined
 *     The layer's dataset (`layer_data.Gate_<channel>`, `layer_data.InUse_<channel>`,
 *     `flightlines.apply_idx`).
 * channel : string
 *     The layer's channel, e.g. "Ch01".
 * channelDiff : Map or null
 *     Pending edits of that channel, Map<gateKey, Map<globalSoundingIndex, 0|1>>.
 *
 * Returns
 * -------
 * Set<number>
 *     The gate keys of gates with no sounding in use. Without InUse flags every value is
 *     in use, so the set is empty.
 */
export function gatesWithoutInUse(dataset, channel, channelDiff) {
  const yDataDict = dataset?.layer_data?.[`Gate_${channel}`];
  const inuseDict = dataset?.layer_data?.[`InUse_${channel}`];
  const applyIdx  = dataset?.flightlines?.apply_idx;
  const result = new Set();
  for (const key of getKeys(yDataDict)) {
    const inuseArr = inuseDict ? getFrom(inuseDict, key) : null;
    const n = getFrom(yDataDict, key)?.length ?? 0;
    // Stop at the first sounding in use (states 0 and 1, see inUseEdits.js).
    let anyInUse = false;
    for (let i = 0; i < n && !anyInUse; i++) {
      anyInUse = soundingState(i, globalSoundingIndex(applyIdx, i), key, inuseArr, channelDiff) <= 1;
    }
    if (!anyInUse) result.add(Number(key));
  }
  return result;
}

/**
 * A layout tree with the `layoutConfig` of some nodes replaced, all in one new tree.
 *
 * Parameters
 * ----------
 * node : object
 *     A flexout layout node (`id`, `widget`, `layoutConfig`, `children`).
 * configsById : Map<string, object>
 *     The new `layoutConfig` of each node to change, by node id.
 *
 * Returns
 * -------
 * object
 *     The tree with those nodes' `layoutConfig` replaced; unchanged branches keep their
 *     identity.
 */
export function withLayoutConfigs(node, configsById) {
  if (!node || typeof node !== 'object') return node;
  if (configsById.has(node.id)) return { ...node, layoutConfig: configsById.get(node.id) };
  if (!Array.isArray(node.children)) return node;
  const children = node.children.map(child => withLayoutConfigs(child, configsById));
  return children.some((c, i) => c !== node.children[i]) ? { ...node, children } : node;
}

// The layer-schema entry every gate layer adds. No default, on purpose: an absent parameter
// is what selects the GEX default, and a default would fill it in.
export const hiddenGatesSchema = {
  type: 'string',
  title: 'Hidden gates',
  description: 'Gates to hide, by gate key as in the GEX (gate 0 is the first), e.g. "0-2, 7". ' +
    'Empty hides nothing; leave it out to hide the gates the GEX turns off (RemoveInitialGates). ' +
    'Set it from the plot\'s right-click menu to change every pane of the same channel.',
};
