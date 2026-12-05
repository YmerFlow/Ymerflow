import { useEffect, useRef, useState } from 'react';
import ReactDOM from 'react-dom';

// Cursor-anchored portal picker, adapted from flexout's PaneMenuDropdown: same
// createPortal + mousedown-to-close, but positioned at a {x, y} point (the drop
// location) instead of an element's rect. Shown when a dataset drop has more than
// one candidate layer type, or exactly one when the pin is adjustable; the user picks
// which layer type to add and, for a current-process dataset, whether to pin it.
//
// The thumbtack header toggles between the pinned absolute path (`<proc>.<ver>.<ds>`) and the
// unpinned relative `current.<in>…<out>` path (`currentPath`). When `pinnable` is false (the
// dataset is unreachable from the active version along the input graph) the pin is forced on and
// greyed out. onPick(item, path) receives the chosen path.
//
// `pinnable` is "the toggle is enabled"; `startPinned` is the initial thumbtack state. They are
// separate: a reachable dataset is pinnable but starts unpinned (relative), while an unreachable
// one is neither pinnable nor relative (locked pinned).
//
// `showPin` (default true) draws the thumbtack strip; the ProcessEditor's process-type
// menu passes false (there is no path to choose). `highlightName` bolds/outlines the item
// whose `name` equals it (the editor highlights its current process type when it is a
// candidate).
export default function DatasetDropMenu({ x, y, items, pinnable, startPinned, pinnedPath, currentPath, onPick, onClose, showPin = true, highlightName }) {
  const dropdownRef = useRef(null);
  // Reachable datasets start unpinned (relative current.<…> path); unreachable ones are locked pinned.
  const [pinned, setPinned] = useState(startPinned ?? !pinnable);

  useEffect(() => {
    const handler = (e) => {
      if (dropdownRef.current?.contains(e.target)) return;
      onClose();
    };
    document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, [onClose]);

  return ReactDOM.createPortal(
    <div
      ref={dropdownRef}
      className="pane-menu-dropdown"
      style={{ position: 'fixed', top: y, left: x, zIndex: 9999 }}
      onClick={e => e.stopPropagation()}
    >
      {showPin && (
        <div style={{ display: 'flex', justifyContent: 'flex-end', padding: '2px 4px' }}>
          <i
            className="fas fa-thumbtack"
            title={pinnable
              ? (pinned ? 'Pinned to this process version (click to follow current)'
                        : 'Following current process (click to pin)')
              : 'Pinned: dataset belongs to another process'}
            style={{
              cursor: pinnable ? 'pointer' : 'not-allowed',
              opacity: pinned ? 1 : 0.4,
              transform: pinned ? 'none' : 'rotate(45deg)',
              color: pinnable ? undefined : '#adb5bd',
            }}
            onMouseDown={e => e.stopPropagation()}
            onClick={pinnable ? (e => { e.stopPropagation(); setPinned(p => !p); }) : undefined}
          />
        </div>
      )}
      <div className="pane-menu-widget-list">
        {items.map(item => (
          <button
            key={item.name}
            type="button"
            onClick={() => onPick(item, pinned ? pinnedPath : currentPath)}
            style={item.name === highlightName
              ? { fontWeight: 'bold', outline: '2px solid #2269A7', outlineOffset: '-2px' }
              : undefined}
          >
            {item.label || item.name}
          </button>
        ))}
      </div>
    </div>,
    document.body,
  );
}
