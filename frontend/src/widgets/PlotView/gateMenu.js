// The "Gates" section PlotView adds to gladly's right-click menu for each gate layer: a
// checkbox per gate (ticked = shown), ten to a row, labeled by gate key, with All, None and
// GEX default buttons. Plain DOM, built fresh on every menu open and discarded with the menu.
// A change applies at once through onChange; the menu stays open.

const GATES_PER_ROW = 10;

/**
 * Build the gate grid of one gate layer.
 *
 * Parameters
 * ----------
 * title : string
 *     Heading of the grid, e.g. "Gates, Ch01".
 * gateKeys : number[]
 *     Every gate of the layer's channel, by gate key, sorted.
 * hidden : Set<number>
 *     The gate keys hidden now (the layer's list, or the GEX default).
 * gexDefault : number[]
 *     The gate keys the GEX hides, shown when "GEX default" is pressed.
 * unused : Set<number>
 *     Gate keys with no in-use sounding in the part; their labels are grey.
 * onChange : function(Set<number> | null)
 *     Called with the new hidden set after every change, or with null for "GEX default"
 *     (no list of its own: the layer falls back to the GEX).
 *
 * Returns
 * -------
 * HTMLElement
 *     The section, to append to the menu element.
 */
export function buildGateGrid({ title, gateKeys, hidden, gexDefault, unused, onChange }) {
  // The grid's own copy of the hidden set: the source for every later click while the menu
  // is open, so quick clicks never read a config that has not caught up yet.
  let current = new Set(hidden);

  const section = document.createElement('div');
  section.setAttribute('data-gladly-control', 'gate-grid');
  Object.assign(section.style, { marginTop: '4px', borderTop: '1px solid #ddd', paddingTop: '3px' });

  // Heading row: the title, then the three buttons.
  const head = document.createElement('div');
  Object.assign(head.style, { display: 'flex', alignItems: 'center', gap: '4px', marginBottom: '2px' });
  const label = document.createElement('span');
  label.textContent = title;
  label.style.marginRight = 'auto';
  head.appendChild(label);
  section.appendChild(head);

  // One checkbox per gate, laid out ten to a row.
  const grid = document.createElement('div');
  Object.assign(grid.style, {
    display: 'grid', gridTemplateColumns: `repeat(${GATES_PER_ROW}, auto)`, columnGap: '6px', rowGap: '1px',
  });
  const boxes = new Map();   // gate key → checkbox
  for (const key of gateKeys) {
    const cell = document.createElement('label');
    cell.title = unused.has(key) ? `Gate ${key}: not in use at any sounding of this part` : `Gate ${key}`;
    Object.assign(cell.style, {
      display: 'flex', alignItems: 'center', gap: '1px', cursor: 'pointer',
      color: unused.has(key) ? '#999' : 'inherit',
    });
    const box = document.createElement('input');
    box.type = 'checkbox';
    box.setAttribute('data-gate', String(key));
    box.style.margin = '0';
    box.addEventListener('change', () => {
      // Ticked means shown, so unticking hides the gate.
      if (box.checked) current.delete(key); else current.add(key);
      onChange(new Set(current));
    });
    cell.appendChild(box);
    cell.appendChild(document.createTextNode(String(key)));
    grid.appendChild(cell);
    boxes.set(key, box);
  }
  section.appendChild(grid);

  // Tick the boxes of the shown gates.
  const refresh = () => { for (const [key, box] of boxes) box.checked = !current.has(key); };
  refresh();

  // A small button that replaces the hidden set and applies it.
  const button = (text, tip, next, value) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.textContent = text;
    b.title = tip;
    Object.assign(b.style, { font: 'inherit', padding: '0 5px', cursor: 'pointer' });
    b.addEventListener('click', () => {
      current = new Set(next());
      refresh();
      onChange(value === undefined ? new Set(current) : value);
    });
    head.appendChild(b);
  };
  button('All', 'Show every gate', () => []);
  button('None', 'Hide every gate', () => gateKeys);
  button('GEX default', 'Hide the gates the GEX turns off (RemoveInitialGates), and forget the list', () => gexDefault, null);

  return section;
}
