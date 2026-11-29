# 07 — Grid-split process

## Status

Plan. Implements [grid-split.md](./architecture/grid-split.md). **Not yet
implemented.** Depends on [03](./03-fanout-and-rootless-output.md) (rootless output)
and on the **external sounding-links** feature (survey-global `sounding_id`;
`docs/plans/sounding-links-and-downline-distance.md`, branch `plan/sounding-links`,
PR YmerFlow/Ymerflow#137) being carried through the data. Its consumer —
blend-join + fragmentable SCI inversion — is [08](./08-join-blend-and-sci.md).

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
duplicates carry the **same `sounding_id`** (from sounding-links) and are reconciled
by blend-join (08). `d` is a user parameter and must be **≥ the inversion's
lateral-constraint range**; matching `d` to the inversion is the **user's
responsibility** — the split does not read or validate inversion settings.

### Output (grid-split.md "Output")
A rootless dataset in today's layout minus the root:
- **Part naming:** `part_path = parts/cell_<i>_<j>` (slug `cell_<i>_<j>`).
- Each cell part written in the usual per-part formats (msgpack, geojson, stats, …),
  exactly as flightline parts are today.
- **Recorded per part:** the cell's **core bbox** (in the dataset CRS), stored
  **alongside the part's `files`** in `info.json`. This is a **new per-part metadata
  field** — extend the `info.json` part entry from `{files: {...}}` to
  `{files: {...}, core_bbox: [x0, y0, x1, y1]}` (confirm exact key/shape). It is the
  geometry [08](./08-join-blend-and-sci.md)'s blend uses (weight 1 at a cell's own
  core-bbox edge, 0 at the adjacent cell's core-bbox edge). The margin `d` is recorded
  as provenance; the blend does not need it.
- **No root** is written — producing a whole survey from overlapping parts requires
  the blend (08).

### Execution model fit
Grid-split is non-fragmentable (one `root` fragment, 01) that happens to write **many
part files + a rootless partial** (no root). The 03 machinery already supports this:
its single `run()` writes all cell parts and a partial `info.json` with
`parts.<cell>` entries (including `core_bbox`) and no top-level `files`; the backend
merge (03) yields the rootless gridded `info.json`. So **no execution-layer change** —
only the new process type + the per-part `core_bbox` field (which the merger carries
through as an ordinary leaf).

## Design decisions to confirm

1. **`core_bbox` key + schema in `info.json`.** Recommend
   `parts.<cell>.core_bbox = [x0, y0, x1, y1]` in the dataset CRS, plus split
   provenance (`cell_size`, `margin`, `crs`) at the dataset level. Confirm the exact
   keys so 08's blend reads them unambiguously. Must survive the generic recursive
   merge (03) as a plain leaf (no conflict — each cell's bbox appears in exactly one
   partial).
2. **Origin offset:** support the optional whole-cell-size offset now or defer.
   Recommend accept the parameter but default to zero offset (pure zone-origin
   alignment).
3. **sounding-links integration point:** confirm `sounding_id` is already present on
   the input soundings (produced upstream by sounding-links) and is simply **carried
   through** unchanged by the split (the split must not renumber). Grid-split does not
   invent identity.
4. **Non-AEM inputs:** explicitly AEM/XYZ-only for now (decision 5 of grid-split.md).
   Confirm the process rejects non-XYZ input with a clear error.
5. **Viewing a gridded dataset before 08:** its parts are overlapping, so naive
   client-side merge (02) would double-count — viewing the *whole* isn't valid until
   blend-join. Confirm the frontend shows per-cell views and a "join to view whole"
   state for gridded rootless datasets (small addition; the whole-survey merge path
   from 02 must **not** be used for overlapping parts).

## Validation — against live local deployment

Prereq: 03 landed; sounding-links present on a test survey.

1. **Split a survey:** run `grid-split` with a chosen `S` and `d` on an XYZ survey
   carrying `sounding_id` → a rootless gridded dataset with `parts/cell_<i>_<j>`
   entries; no root; each part has `core_bbox` recorded.
2. **Alignment:** verify cell boundaries are at integer multiples of `S` from the UTM
   zone origin and a known sounding lands in the expected `(i,j)` core cell.
3. **No empty cells:** every emitted cell has ≥1 core sounding; no cell exists without
   one.
4. **Overlap duplication:** a sounding in a margin overlap appears in >1 cell part,
   with the **same `sounding_id`** in each (carried through, not renumbered).
5. **Core bbox correctness:** each `core_bbox` equals `[i·S,(i+1)·S]×[j·S,(j+1)·S]`;
   it survives the backend partial merge intact.
6. **Per-cell viewable; whole guarded:** cells view individually; the frontend does
   **not** offer an (invalid) naive whole-survey merge for the gridded dataset — it
   points to join (08).

Pass = a correctly aligned, no-empty-cell, overlapping gridded rootless dataset with
per-cell core bboxes and carried-through `sounding_id`s.

## Affected files

- New process type `grid-split` —
  `deps/aem-processes/aem_processes/grid_split_process.py` (confirm module home),
  registered in `ymerflow.process_types` entry points.
- `deps/aem-processes/aem_processes/dataset_utils.py` — allow a per-part `core_bbox`
  (and dataset-level split provenance) in the partial `info.json` the per-part writer
  (03) emits; the generic merger (03, backend) carries it through unchanged.
- `frontend/src/datamodel/dataset.js` / `webxtile.js` — gridded (overlapping) rootless
  datasets must not use the naive whole-survey part-merge (02); show a "join to view
  whole" state (decision 5).
- `setup.py` / package entry points — register `grid-split`.

## Not doing

- **No blend / whole-survey reconstruction** — that is [08](./08-join-blend-and-sci.md).
- Grid-split does not read or validate inversion settings (user matches `d` to the
  lateral-constraint range).
- Non-AEM dataset types (AEM/XYZ-only for now).
