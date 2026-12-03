import React, { createContext, useEffect, useMemo, useRef, useState } from 'react';
import { PlotGroup } from 'gladly-plot';
import { createReadoutStore } from './plotReadoutStore';

export const PlotGroupContext = createContext(null);

export function PlotGroupProvider({ children }) {
  const groupRef = useRef(null);
  const apiRef = useRef(null);
  // Per-plot "write my current config back into the layout" callbacks, keyed by plot id.
  // Used to fan a persist out across the whole linked workspace (a lock's pinned range, a
  // reset) — see saveAllPlots.
  const saversRef = useRef(new Map());
  // Per-plot "set hidden_gates on my gate layers of this channel" callbacks, keyed by plot id.
  // A gate checkbox in one plot's menu fans out through these to every plot of the workspace,
  // so the panes of one channel stay linked (see setHiddenGatesAll).
  const gateSettersRef = useRef(new Map());
  const [plotCount, setPlotCount] = useState(0);

  if (!groupRef.current) {
    groupRef.current = new PlotGroup({}, { autoLink: true });
  }
  if (!apiRef.current) {
    // Stable function identities across renders (captured once). plotCount lives in
    // React state only so the workspace status bar can hide when no plot is open.
    const readout = createReadoutStore();
    apiRef.current = {
      addPlot:    (name, plot, save, setHiddenGates) => {
        groupRef.current?.add(name, plot);
        if (save) saversRef.current.set(name, save);
        if (setHiddenGates) gateSettersRef.current.set(name, setHiddenGates);
        setPlotCount(c => c + 1);
      },
      removePlot: (name) => {
        groupRef.current?.remove(name);
        saversRef.current.delete(name);
        gateSettersRef.current.delete(name);
        setPlotCount(c => Math.max(0, c - 1));
      },
      // Persist every open plot's current config. A reset or a range lock changes the
      // shared range on every linked plot, not just the one acted on, so each must write
      // its own config back. Errors are isolated so one plot cannot block the rest.
      saveAllPlots: () => {
        for (const save of saversRef.current.values()) {
          try { save(); } catch (e) { console.error('[PlotGroup] saveAllPlots:', e); }
        }
      },
      // Write one channel's hidden gates into every gate layer of that channel in every open
      // plot, and persist each, the way a typed axis limit reaches every linked plot. `value`
      // is a gate list string, or undefined to remove the lists (back to the GEX default).
      setHiddenGatesAll: (channel, value) => {
        for (const set of gateSettersRef.current.values()) {
          try { set(channel, value); } catch (e) { console.error('[PlotGroup] setHiddenGatesAll:', e); }
        }
      },
      publishReadout:   readout.publish,
      subscribeReadout: readout.subscribe,
    };
  }

  useEffect(() => {
    return () => {
      groupRef.current?.destroy();
      groupRef.current = null;
    };
  }, []);

  const value = useMemo(
    () => ({ ...apiRef.current, hasPlots: plotCount > 0 }),
    [plotCount]
  );

  return (
    <PlotGroupContext.Provider value={value}>
      {children}
    </PlotGroupContext.Provider>
  );
}
