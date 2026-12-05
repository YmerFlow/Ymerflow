import React, { useState, useContext, useRef, useEffect, useMemo } from 'react';
import { ProcessContext } from '../ProcessContext';
import { loadDataset } from '../datamodel/dataset';
import { encodeSeg } from '../datamodel/datasetPath';
import { resolveProcessPath, resolveDatasetPath, relativeDatasetPathFromCurrent, versionChildren } from '../datamodel/processRef';
import { useSearchDatasets } from '../datamodel/useQueries';
import { datasetMatchesMediatypes } from './mediatypeMatch';
import { useDatasetDrop } from '../dnd/datasetDnd';
import { useDatasetLookup } from '../dnd/useDroppedDataset';
import DatasetDropMenu from '../dnd/DatasetDropMenu';

export default function DatasetColumnCombobox({ value, onChange, mode, targetMediatypes }) {
  const { processes, fetchedData, datasetObjects, currentProject, activeProcess } = useContext(ProcessContext);

  // Resolve media types for datasets owned by *other* process versions (the
  // combobox only has their URLs). The current version's datasets carry their
  // parts on the loaded Dataset instances in datasetObjects. Only fetched when a
  // constraint is actually present; the query is shared/cached with DatasetSelector.
  const constrained = !!(targetMediatypes && targetMediatypes.length);
  const { data: allDatasets = [] } = useSearchDatasets('', true, currentProject, {
    enabled: constrained && !!currentProject,
  });
  const datasetById = useMemo(
    () => new Map(allDatasets.map(d => [d.id, d])),
    [allDatasets],
  );

  // Whether a path listed in `dataset` mode passes the media-type constraint.
  // Unconstrained → always true. A dataset we cannot yet classify (search cache
  // miss) is kept rather than hidden.
  const datasetPathAllowed = (dsName, outputUrl) => {
    if (!constrained) return true;
    if (outputUrl === undefined) {
      // current.<ds> — use the loaded Dataset instance (has .parts)
      const dsObj = datasetObjects?.[dsName];
      return dsObj ? datasetMatchesMediatypes(dsObj, targetMediatypes) : true;
    }
    const ds = datasetById.get(outputUrl.split('/').pop());
    return ds ? datasetMatchesMediatypes(ds, targetMediatypes) : true;
  };
  const [inputValue, setInputValue] = useState(value || '');
  const [options, setOptions] = useState([]);
  const [open, setOpen] = useState(false);
  const [lazilyLoadedColumns, setLazilyLoadedColumns] = useState(new Map());
  const wrapperRef = useRef(null);

  // Drop target (D1/D2) — only datasetPath fields render mode="dataset", so only
  // they accept a dropped dataset. A dataset reachable from the active version along
  // the input graph opens the pin toggle (default to the relative current.<in>…<out>
  // path); an unreachable one writes the pinned <proc>.<ver>.<ds> path directly.
  const { matches } = useDatasetLookup();
  const [dropMenu, setDropMenu] = useState(null);
  const handleDrop = (item, offset) => {
    const pinnedPath = item.datasetPath;
    const relPath = relativeDatasetPathFromCurrent(
      activeProcess, processes, item.processId, item.processVersion, item.datasetPath.split('.')[2]);
    if (relPath == null) { onChange(pinnedPath); setInputValue(pinnedPath); return; }
    setDropMenu({ x: offset?.x ?? 0, y: offset?.y ?? 0, pinnedPath, currentPath: relPath });
  };
  const dropRef = useDatasetDrop(handleDrop, item => mode === 'dataset' && matches(item, targetMediatypes));

  // Sync external value changes
  useEffect(() => {
    setInputValue(value || '');
  }, [value]);

  // Close dropdown when clicking outside
  useEffect(() => {
    function handleClickOutside(e) {
      if (wrapperRef.current && !wrapperRef.current.contains(e.target)) {
        setOpen(false);
      }
    }
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, []);

  // Anchor-relative, two-hop option generator (docs/plans/plotview-dataset-path-graph-walk.md).
  // The anchor = the longest committed prefix (up to the last '.') that resolveProcessPath
  // resolves to a version; the fragment after it filters the final segment. With a resolved
  // anchor we expand its hop-1 children (outputs + inputs) and, under each descendable input,
  // hop-2. With no resolved prefix we list the base process paths and each base's hop-1 — which
  // subsumes the old flat list (current.<ds>, <proc>.<ver>.<ds>) while adding input terminals.
  const buildOptions = (filter = '') => {
    const lower = filter.toLowerCase();
    const opts = [];
    const seen = new Set();
    const add = (path) => {
      if (seen.has(path) || (filter && !path.toLowerCase().includes(lower))) return;
      seen.add(path);
      opts.push(path);
    };

    // A terminal dataset path → its column options (column mode only): real columns for the
    // active version's own output (already in fetchedData), lazily-loaded columns if fetched,
    // else a greyed stub until a lazy load fills it in.
    const emitColumns = (dsPath, realName, isActiveOutput) => {
      if (isActiveOutput && fetchedData?.[realName]) {
        for (const col of (fetchedData[realName].columns?.() || [])) add(`${dsPath}.${col}`);
      } else if (lazilyLoadedColumns.has(dsPath)) {
        for (const col of lazilyLoadedColumns.get(dsPath)) add(`${dsPath}.${col}`);
      } else {
        add(`${dsPath}.<column>`);
      }
    };

    // Emit a version's hop children under `anchorPath`; return its descendable input children
    // (resolvable, done producers) so the caller can expand hop-2.
    const emitChildren = (anchorPath, versionObj, isActiveVersion) => {
      const { outputs, inputs } = versionChildren(versionObj, processes);
      if (mode !== 'process') {
        // Outputs are terminal datasets (an output is never a process path).
        for (const { seg, realName, url } of outputs) {
          const u = isActiveVersion ? undefined : url;
          if (mode === 'dataset') { if (datasetPathAllowed(realName, u)) add(`${anchorPath}.${seg}`); }
          else emitColumns(`${anchorPath}.${seg}`, realName, isActiveVersion);
        }
      }
      // Inputs: a terminal input dataset (dataset/column) and a descendable process-path step.
      for (const { seg, producer, sourceDatasetName, url } of inputs) {
        if (!producer) continue;  // only a done producer is resolvable / plottable
        const path = `${anchorPath}.${seg}`;
        if (mode === 'process') add(path);
        else if (mode === 'dataset') { if (datasetPathAllowed(sourceDatasetName, url)) add(path); }
        else emitColumns(path, sourceDatasetName, false);
      }
      return inputs.filter(i => i.producer);
    };

    const activeRef = resolveProcessPath('current', activeProcess, processes);
    const isActive = (vo) => !!activeRef && vo === activeRef.versionObj;

    const lastDot = filter.lastIndexOf('.');
    const prefix = lastDot >= 0 ? filter.slice(0, lastDot) : '';
    const anchor = prefix ? resolveProcessPath(prefix, activeProcess, processes) : null;

    if (anchor) {
      const descend = emitChildren(prefix, anchor.versionObj, isActive(anchor.versionObj));
      for (const { seg, producer } of descend) emitChildren(`${prefix}.${seg}`, producer.versionObj, false);
    } else {
      const bases = [];
      if (activeRef) bases.push({ path: 'current', versionObj: activeRef.versionObj });
      for (const proc of (processes || [])) {
        for (const ver of (proc.versions || [])) bases.push({ path: `${encodeSeg(proc.name)}.${ver.version}`, versionObj: ver });
      }
      for (const base of bases) {
        if (mode === 'process') add(base.path);
        emitChildren(base.path, base.versionObj, base.path === 'current');
      }
    }

    return opts;
  };

  // In column mode, fetch the columns of the dataset the typed value's prefix names (via the
  // variable-length resolver), unless it is the active version's own output (columns already in
  // fetchedData) or already loaded. Keyed by the dataset-path prefix string, which emitColumns reads.
  const triggerLazyLoad = (val) => {
    if (mode !== 'column') return;
    const r = resolveDatasetPath(val, activeProcess, processes);
    if (!r?.datasetId) return;
    const dsPath = val.split('.').slice(0, r.consumed).join('.');
    const activeRef = resolveProcessPath('current', activeProcess, processes);
    if (dsPath.startsWith('current.') && r.consumed === 2 && activeRef && r.versionObj === activeRef.versionObj) return;
    if (lazilyLoadedColumns.has(dsPath)) return;
    loadDataset(r.datasetId, currentProject)
      .then(dsObj => dsObj.fetchData('all').then(() => dsObj))
      .then(dsObj => setLazilyLoadedColumns(prev => new Map(prev).set(dsPath, dsObj.columns?.() || [])))
      .catch(() => {});
  };

  const handleInputChange = (e) => {
    const val = e.target.value;
    setInputValue(val);
    setOptions(buildOptions(val));
    setOpen(true);
    triggerLazyLoad(val);
  };

  const handleFocus = () => {
    setOptions(buildOptions(inputValue));
    setOpen(true);
  };

  const handleSelect = (opt) => {
    if (opt.endsWith('.<column>')) return;
    setInputValue(opt);
    onChange(opt);
    setOpen(false);
  };

  return (
    <div
      ref={node => { wrapperRef.current = node; if (mode === 'dataset') dropRef(node); }}
      style={{ position: 'relative' }}
    >
      <input
        type="text"
        value={inputValue}
        onChange={handleInputChange}
        onFocus={handleFocus}
        style={{ width: '100%', fontFamily: 'monospace', fontSize: '12px', padding: '4px 6px', border: '1px solid #ced4da', borderRadius: '4px' }}
      />
      {open && options.length > 0 && (
        <ul style={{
          position: 'absolute',
          top: '100%',
          left: 0,
          right: 0,
          maxHeight: 220,
          overflowY: 'auto',
          background: 'white',
          border: '1px solid #ced4da',
          borderRadius: '0 0 4px 4px',
          margin: 0,
          padding: 0,
          listStyle: 'none',
          zIndex: 1050,
          boxShadow: '0 2px 6px rgba(0,0,0,0.12)',
        }}>
          {options.map((opt, i) => (
            <li
              key={i}
              onMouseDown={(e) => { e.preventDefault(); handleSelect(opt); }}
              style={{
                padding: '4px 8px',
                cursor: opt.endsWith('.<column>') ? 'default' : 'pointer',
                fontFamily: 'monospace',
                fontSize: '12px',
                color: opt.endsWith('.<column>') ? '#999' : 'inherit',
                borderBottom: i < options.length - 1 ? '1px solid #f0f0f0' : 'none',
              }}
              onMouseEnter={(e) => { if (!opt.endsWith('.<column>')) e.currentTarget.style.background = '#e9ecef'; }}
              onMouseLeave={(e) => { e.currentTarget.style.background = 'white'; }}
            >
              {opt}
            </li>
          ))}
        </ul>
      )}
      {dropMenu && (
        <DatasetDropMenu
          x={dropMenu.x}
          y={dropMenu.y}
          items={[{ name: 'use', label: 'Use dataset' }]}
          pinnable
          pinnedPath={dropMenu.pinnedPath}
          currentPath={dropMenu.currentPath}
          onPick={(_, path) => { onChange(path); setInputValue(path); setDropMenu(null); }}
          onClose={() => setDropMenu(null)}
        />
      )}
    </div>
  );
}
