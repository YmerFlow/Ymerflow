import React, { useState, useContext, useRef, useEffect, useMemo } from 'react';
import { ProcessContext } from '../ProcessContext';
import { loadDataset } from '../datamodel/dataset';
import { encodeSeg } from '../datamodel/datasetPath';
import { datasetIdFromRefUrl } from '../datamodel/datasetUrl';
import { resolveProcessPath, resolveDatasetPath, relativeDatasetPathFromCurrent, versionChildren,
  toPinnedPath, toRelativePath } from '../datamodel/processRef';
import { asList, normalizeOut } from '../datamodel/pathList';
import { useSearchDatasets } from '../datamodel/useQueries';
import { datasetMatchesMediatypes } from './mediatypeMatch';
import { useDatasetDrop } from '../dnd/datasetDnd';
import { useDatasetLookup } from '../dnd/useDroppedDataset';
import DatasetDropMenu from '../dnd/DatasetDropMenu';

// One editable autocomplete input + its dropdown, over a single committed entry.
// It owns its own text buffer / options / open state; `buildOptions` and
// `triggerLazyLoad` come from the parent (they read shared lazy-load / media state).
// A value is committed by selecting an option or pressing Enter — `onCommit(path)`.
// `clearOnCommit` empties the field after a commit (the trailing "add" row).
function ComboRow({ value, placeholder, buildOptions, triggerLazyLoad, onCommit, clearOnCommit }) {
  const [inputValue, setInputValue] = useState(value || '');
  const [options, setOptions] = useState([]);
  const [open, setOpen] = useState(false);
  const wrapperRef = useRef(null);

  useEffect(() => { setInputValue(value || ''); }, [value]);

  useEffect(() => {
    function handleClickOutside(e) {
      if (wrapperRef.current && !wrapperRef.current.contains(e.target)) setOpen(false);
    }
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, []);

  const commit = (val) => {
    if (!val || val.endsWith('.<column>')) return;
    setOpen(false);
    if (clearOnCommit) setInputValue('');
    onCommit(val);
  };
  const handleInputChange = (e) => {
    const val = e.target.value;
    setInputValue(val);
    setOptions(buildOptions(val));
    setOpen(true);
    triggerLazyLoad(val);
  };
  const handleFocus = () => { setOptions(buildOptions(inputValue)); setOpen(true); };
  const handleKeyDown = (e) => { if (e.key === 'Enter') { e.preventDefault(); commit(inputValue); } };

  return (
    <div ref={wrapperRef} style={{ position: 'relative', flex: 1 }}>
      <input
        type="text"
        value={inputValue}
        placeholder={placeholder}
        onChange={handleInputChange}
        onFocus={handleFocus}
        onKeyDown={handleKeyDown}
        style={{ width: '100%', fontFamily: 'monospace', fontSize: '12px', padding: '4px 6px', border: '1px solid #ced4da', borderRadius: '4px' }}
      />
      {open && options.length > 0 && (
        <ul style={{
          position: 'absolute', top: '100%', left: 0, right: 0, maxHeight: 220, overflowY: 'auto',
          background: 'white', border: '1px solid #ced4da', borderRadius: '0 0 4px 4px',
          margin: 0, padding: 0, listStyle: 'none', zIndex: 1050, boxShadow: '0 2px 6px rgba(0,0,0,0.12)',
        }}>
          {options.map((opt, i) => (
            <li
              key={i}
              onMouseDown={(e) => { e.preventDefault(); commit(opt); }}
              style={{
                padding: '4px 8px',
                cursor: opt.endsWith('.<column>') ? 'default' : 'pointer',
                fontFamily: 'monospace', fontSize: '12px',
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
    </div>
  );
}

export default function DatasetColumnCombobox({ value, onChange, mode, targetMediatypes }) {
  const { processes, fetchedData, datasetObjects, currentProject, activeProcess } = useContext(ProcessContext);

  // The ordered list of alternatives this field holds (first that resolves wins). Edits
  // persist via normalizeOut so a single-alternative field stays the bare string it is today.
  const list = asList(value);
  const update = (next) => onChange(normalizeOut(next));
  const setEntry = (i, v) => { const n = [...list]; n[i] = v; update(n); };
  const appendEntry = (v) => update([...list, v]);
  const removeEntry = (i) => update(list.filter((_, j) => j !== i));
  const moveEntry = (i, d) => {
    const j = i + d;
    if (j < 0 || j >= list.length) return;
    const n = [...list];
    [n[i], n[j]] = [n[j], n[i]];
    update(n);
  };
  // Flip one entry between its pinned-absolute and relative (current.*) forms.
  const togglePin = (i) => {
    const v = list[i];
    const pinned = !String(v).startsWith('current');
    const next = pinned ? toRelativePath(v, activeProcess, processes, mode)
                        : toPinnedPath(v, activeProcess, processes, mode);
    if (next != null) setEntry(i, next);
  };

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
    const ds = datasetById.get(datasetIdFromRefUrl(outputUrl));
    return ds ? datasetMatchesMediatypes(ds, targetMediatypes) : true;
  };
  const [lazilyLoadedColumns, setLazilyLoadedColumns] = useState(new Map());

  // Drop target (D1/D2) — only datasetPath fields render mode="dataset", so only
  // they accept a dropped dataset. A dataset reachable from the active version along
  // the input graph opens the pin toggle (default to the relative current.<in>…<out>
  // path); an unreachable one appends the pinned <proc>.<ver>.<ds> path directly. The
  // dropped path is *appended* as a new alternative rather than overwriting.
  const { matches } = useDatasetLookup();
  const [dropMenu, setDropMenu] = useState(null);
  const handleDrop = (item, offset) => {
    const pinnedPath = item.datasetPath;
    const relPath = relativeDatasetPathFromCurrent(
      activeProcess, processes, item.processId, item.processVersion, item.datasetPath.split('.')[2]);
    if (relPath == null) { appendEntry(pinnedPath); return; }
    setDropMenu({ x: offset?.x ?? 0, y: offset?.y ?? 0, pinnedPath, currentPath: relPath });
  };
  const dropRef = useDatasetDrop(handleDrop, item => mode === 'dataset' && matches(item, targetMediatypes));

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

  // A pin-toggle thumbtack for a committed entry: filled when pinned (absolute), rotated
  // when relative (current.*), greyed/disabled when the transform does not apply (the value
  // is unresolvable, or — for unpin — its version is unreachable from current).
  const renderPin = (entry, i) => {
    const pinned = !String(entry).startsWith('current');
    const canToggle = (pinned ? toRelativePath(entry, activeProcess, processes, mode)
                              : toPinnedPath(entry, activeProcess, processes, mode)) != null;
    return (
      <i
        className="fas fa-thumbtack"
        title={canToggle
          ? (pinned ? 'Pinned to this process version (click to follow current)'
                    : 'Following current process (click to pin)')
          : (pinned ? 'Pinned: this version is not reachable from the current process'
                    : 'Cannot pin: path does not resolve')}
        style={{
          cursor: canToggle ? 'pointer' : 'not-allowed',
          opacity: pinned ? 1 : 0.4,
          transform: pinned ? 'none' : 'rotate(45deg)',
          color: canToggle ? undefined : '#adb5bd',
          flexShrink: 0,
          width: 14,
          textAlign: 'center',
        }}
        onMouseDown={e => e.stopPropagation()}
        onClick={canToggle ? (() => togglePin(i)) : undefined}
      />
    );
  };

  const arrowBtnStyle = (enabled) => ({
    border: 'none', background: 'none', padding: 0, lineHeight: 1,
    fontSize: '10px', cursor: enabled ? 'pointer' : 'default',
    color: enabled ? '#495057' : '#ced4da',
  });
  const iconBtnStyle = { border: 'none', background: 'none', cursor: 'pointer', color: '#868e96', flexShrink: 0, fontSize: '13px', padding: '0 2px' };

  return (
    <div
      ref={node => { if (mode === 'dataset') dropRef(node); }}
      style={{ display: 'flex', flexDirection: 'column', gap: 2 }}
    >
      {list.map((entry, i) => (
        <div key={i} style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
          <div style={{ display: 'flex', flexDirection: 'column', flexShrink: 0 }}>
            <button type="button" title="Move up" style={arrowBtnStyle(i > 0)}
              onClick={() => moveEntry(i, -1)} disabled={i === 0}>▲</button>
            <button type="button" title="Move down" style={arrowBtnStyle(i < list.length - 1)}
              onClick={() => moveEntry(i, 1)} disabled={i === list.length - 1}>▼</button>
          </div>
          {renderPin(entry, i)}
          <ComboRow
            value={entry}
            buildOptions={buildOptions}
            triggerLazyLoad={triggerLazyLoad}
            onCommit={(v) => setEntry(i, v)}
          />
          <button type="button" title="Remove" style={iconBtnStyle} onClick={() => removeEntry(i)}>✕</button>
        </div>
      ))}
      {/* Trailing add row: committing a value appends a new alternative. Keyed by the
          list length so it remounts (clears) after each append. */}
      <div key={`add-${list.length}`} style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
        <div style={{ width: 14, flexShrink: 0 }} />
        <div style={{ width: 14, flexShrink: 0 }} />
        <ComboRow
          value=""
          placeholder={list.length ? 'add alternative…' : undefined}
          buildOptions={buildOptions}
          triggerLazyLoad={triggerLazyLoad}
          onCommit={appendEntry}
          clearOnCommit
        />
        <div style={{ width: 17, flexShrink: 0 }} />
      </div>
      {dropMenu && (
        <DatasetDropMenu
          x={dropMenu.x}
          y={dropMenu.y}
          items={[{ name: 'use', label: 'Use dataset' }]}
          pinnable
          pinnedPath={dropMenu.pinnedPath}
          currentPath={dropMenu.currentPath}
          onPick={(_, path) => { appendEntry(path); setDropMenu(null); }}
          onClose={() => setDropMenu(null)}
        />
      )}
    </div>
  );
}
