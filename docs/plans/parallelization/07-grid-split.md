# 07 — Grid-split process

## Status

Plan. Implements [grid-split.md](./architecture/grid-split.md). **Not yet
implemented.** Depends only on [03](./03-fanout-and-rootless-output.md) (rootless
output). **No external dependency** — the per-sounding match key join uses is
`(line_id, xdist)`, already in the data, which the split carries through unchanged. Its
consumer — blend-join + fragmentable SCI inversion — is
[08](./08-join-blend-and-sci.md).

## Goal

Add a **`grid-split`** process that repartitions a survey's soundings into
**overlapping UTM-aligned square grid cells**, writing a **rootless gridded dataset**
whose parts are cells (not flightlines), and recording each cell's **core bbox** for
the later blend. A fragmentable SCI inversion (08) then maps one fragment per cell in
parallel, and blend-join (08) reconciles the overlaps.

## Today (confirmed in code)

- `DatasetWriter` partitions a dataset **by flightline** (`write_parts:199-210`,
  slug = `slugify(str(line_id))`). There is no spatial/cell partitioning.
- Parts carry per-part files + stats in `info.json` `parts.<name>.files`
  (`write_info:235`). There is no per-part extra metadata (like a bbox) today —
  `info.json` part entries hold only a `files` map.
- A dataset carries a CRS: XYZ `model_info['projection']` (EPSG int), MagData
  `meta['crs']` (per the project memory on CRS quantity kinds).

## Design

### Shape
Grid-split takes one dataset and writes a **rootless** dataset whose parts are grid
cells. It is a **whole-survey, non-fragmentable** process: it must see every
sounding's position to place it, so it reads the whole input (all parts if the input
is itself rootless, via the `info.json` manifest — 03) in a single pass. It is
`O(survey)` but single-pass and cheap next to the inversion it feeds — not on any
per-edit hot path. For now it is **AEM/XYZ-specific**: it grids on projected `(x, y)`
in the dataset's CRS.

### The grid (grid-split.md "The grid")
- **Cell size** `S` (CRS units), user-chosen square.
- **Alignment** to the **UTM zone origin**: boundaries at integer multiples of `S`
  from the zone origin. A sounding at `(x, y)` has core cell
  `(i, j) = (floor(x/S), floor(y/S))`; cell `(i,j)`'s **core bbox** is
  `[i·S,(i+1)·S] × [j·S,(j+1)·S]`. Deterministic, independent of survey extent. An
  optional origin offset is expressed in **whole cell sizes** and excludes the margin.
- **Which cells exist:** a cell is generated **iff ≥1 sounding has its position in
  that cell's core bbox** — **no empty cells**, every cell has ≥1 core sounding
  (discovered from data).
- **CRS:** everything in the dataset's own CRS (its UTM zone), assumed present.

### Membership and margin
Each cell part contains soundings within **core ∪ margin**, where the margin is a
**symmetric halo of fixed distance `d`** (CRS units) around the core bbox. A sounding
in an overlap appears in **more than one** cell part — once as a core sounding of its
own cell, again in each neighbour whose margin it falls into. After inversion those
duplicates carry the **same `(line_id, xdist)`** (carried through unchanged) and are
reconciled by blend-join (08). `d` is a user parameter and must be **≥ the inversion's
lateral-constraint range**; matching `d` to the inversion is the **user's
responsibility** — the split does not read or validate inversion settings.

### Output (grid-split.md "Output")
A rootless dataset in today's layout minus the root:
- **Part naming:** `part_path = parts/cell_<i>_<j>` (slug `cell_<i>_<j>`).
- Each cell part written in the usual per-part formats (msgpack, geojson, stats, …),
  exactly as flightline parts are today.
- **Recorded per part:** a per-cell **`gridding`** block stored **alongside the part's
  `files`** in `info.json` — extend the part entry from `{files: {...}}` to
  `{files: {...}, gridding: {bbox: [x0, y0, x1, y1], margin: d}}` (decision 1).
  `gridding.bbox` is the cell's **core bbox** (dataset CRS), the geometry
  [08](./08-join-blend-and-sci.md)'s blend uses (weight 1 at a cell's own core-bbox
  edge, 0 at the adjacent cell's core-bbox edge); `gridding.margin` is the halo `d`,
  recorded as provenance (the blend does not need it). This is a pure split↔join
  contract.
- **No root** is written — producing a whole survey from overlapping parts requires
  the blend (08).

### Execution model fit
Grid-split is non-fragmentable (one `root` fragment, 01) that happens to write **many
part files + a rootless marker** (no root). The 03 machinery already supports this:
its single `run()` writes all cell parts and an `index.json` marker with
`parts.<cell>` entries (including the `gridding` block) and no top-level `files`; the
backend merge (03) yields the rootless gridded `info.json`. So **no execution-layer
change** — only the new process type + the per-part `gridding` block (which the merger
carries
through as an ordinary leaf).

## Design decisions to confirm

1. **Gridding metadata schema — CONFIRMED: `parts.<cell>.gridding.{bbox, margin}`.**
   Per cell part, `parts.<cell>.gridding.bbox = [x0, y0, x1, y1]` (the core bbox, in the
   dataset CRS) and `parts.<cell>.gridding.margin` (the halo distance, as provenance).
   This is purely a **sync contract between split (writer) and join (reader)** — nothing
   else reads it. It rides through the generic marker merge (03) as a plain leaf (one
   cell per marker, no conflict). No dataset-level `cell_size`/`crs` keys needed — join
   only needs the per-cell bbox, and the CRS travels with the data.
2. **Origin offset — CONFIRMED: none.** Cells are always at whole multiples of `S`
   from the zone origin; no offset parameter. The recorded `gridding.bbox` is the
   **cell core only (margin excluded)**: left edge `x = i·S`, right `x = (i+1)·S` (same
   in y). The cell's *content* including the halo `M` extends to `x = i·S − M` (left)
   and `(i+1)·S + M` (right) — i.e. content extent = `gridding.bbox` expanded by `M` on
   all sides.
3. **Match key — CONFIRMED: `(line_id, xdist)`, no external dependency.** Join matches
   overlap duplicates by `(line_id, xdist)` — flightline id + downline distance,
   **already in the data** — not a global `sounding_id`, so **no sounding-links
   dependency**. Grid-split just **carries `(line_id, xdist)` through unchanged** into
   each cell part (a sounding duplicated into N cells keeps the *same* pair); the split
   never recomputes or renumbers them, so duplicates stay bit-identical and match
   exactly. (If `xdist` isn't already present, derive it deterministically *before*
   split.)
4. **Input types — CONFIRMED: declared mimetypes, no bespoke rejection.** Split and
   join are **dataset-type-specific** processes that declare their accepted input
   mimetypes; for now that is **XYZ (both data and model)**. A non-XYZ dataset simply
   has **no process that accepts it** — handled by the generic input-mimetype matching
   (same required-mimetype mechanism as 09 #5), **not** a special error path. Other
   dataset types get gridding/join when someone writes a process that declares them.
5. **Viewing a gridded dataset — the UI shows what it can (per-cell), no "join to
   view" mandate.** The cells overlap, so 02's naive whole-survey merge would
   double-count and **must not** be used for overlapping parts — so the current viz has
   no valid *whole* view for a gridded rootless dataset and the UI simply shows what it
   can (per-cell). This is a property of the dataset type's visualization capability
   (which could evolve), **not** a rule that you must run join to view; join is an
   ordinary process you run to produce a blended whole for its own sake (08). Confirm
   the per-cell view works and the naive whole-merge path is disabled for overlapping
   parts.

## Validation — against live local deployment

Prereq: 03 landed.

1. **Split a survey:** run `grid-split` with a chosen `S` and `d` on an XYZ survey
   carrying `(line_id, xdist)` → a rootless gridded dataset with `parts/cell_<i>_<j>`
   entries; no root; each part has its `gridding.bbox` recorded.
2. **Alignment:** verify cell boundaries are at integer multiples of `S` from the UTM
   zone origin and a known sounding lands in the expected `(i,j)` core cell.
3. **No empty cells:** every emitted cell has ≥1 core sounding; no cell exists without
   one.
4. **Overlap duplication:** a sounding in a margin overlap appears in >1 cell part,
   with the **same `(line_id, xdist)`** in each (carried through, not recomputed).
5. **Core bbox correctness:** each `gridding.bbox` equals `[i·S,(i+1)·S]×[j·S,(j+1)·S]`;
   it survives the backend marker merge intact.
6. **Per-cell viewable; naive whole-merge disabled:** cells view individually; the
   frontend does **not** apply the (invalid) naive whole-survey merge for an
   overlapping gridded dataset — it just shows what it can (per-cell). A blended whole
   comes from running join (08), not from a view-time mandate.

Pass = a correctly aligned, no-empty-cell, overlapping gridded rootless dataset with
per-cell `gridding.bbox` and carried-through `(line_id, xdist)`.

## Affected files

- New process type `grid-split` —
  `deps/aem-processes/aem_processes/grid_split_process.py` (confirm module home),
  registered in `ymerflow.process_types` entry points.
- `deps/aem-processes/aem_processes/dataset_utils.py` — allow a per-part `gridding`
  block (`{bbox, margin}`) in the `index.json` marker the per-part writer (03) emits;
  the generic merger (03, backend) carries it through unchanged.
- `frontend/src/datamodel/dataset.js` / `webxtile.js` — gridded (overlapping) rootless
  datasets must not use the naive whole-survey part-merge (02); the UI just shows what
  it can (per-cell), no whole view offered (decision 5).
- `setup.py` / package entry points — register `grid-split`.

## Not doing

- **No blend / whole-survey reconstruction** — that is [08](./08-join-blend-and-sci.md).
- Grid-split does not read or validate inversion settings (user matches `d` to the
  lateral-constraint range).
- Non-AEM dataset types (AEM/XYZ-only for now).
