# 08 — Join blend branch + SCI end-to-end

## Status

Plan. Completes [join.md](./architecture/join.md) (the blending branch) and wires the
full **spatially-constrained inversion (SCI)** flow. **Not yet implemented.** Depends
on [06](./06-join-concat.md) (the `join` process + rooted output machinery),
[07](./07-grid-split.md) (overlapping gridded parts + per-cell core bboxes), the
fan-out/reuse/parallelism from [03](./03-fanout-and-rootless-output.md)–[05](./05-fragment-reuse.md),
and the **external sounding-links** feature (survey-global `sounding_id`).

## Goal

1. Add `join`'s **blend** branch: reconcile the soundings duplicated across
   overlapping cells into one whole survey, by **weighted average** keyed on
   `sounding_id`, re-partitioned by flightline.
2. Mark the **inversion** process **fragmentable** so it maps one fragment per cell
   part (parallelism + reuse from 03–05 apply unchanged).
3. Validate the end-to-end SCI flow: **import → grid-split → inversion → join**.

## Today after 06/07 (confirmed / expected)

- `join` (06) produces a rooted, line-partitioned dataset from a **non-overlapping**
  rootless input by concatenation, via `DatasetWriter.write()`.
- `grid-split` (07) produces a **rootless gridded** dataset: parts
  `parts/cell_<i>_<j>` with a per-part `core_bbox` and carried-through `sounding_id`.
- Fan-out (03) maps a fragmentable process over input parts; with cell parts as
  input, an inversion fans out one fragment per cell. Parallelism (04) spreads them;
  reuse (05) re-runs only changed cells.

## Design

### 1. `join` blend branch (join.md "Blending overlapping parts")
When the input is **gridded** (overlapping cell parts — detectable by the presence of
per-part `core_bbox` from 07), join must **blend** rather than concatenate:

- **Match duplicates by `sounding_id`** — the survey-global integer assigned once at
  full rate (sounding-links) and carried unchanged through split and inversion. For
  each `sounding_id`, gather every cell's row for that sounding. Join depends on this
  identity; it invents none of its own.
- **Always blend — no separate dedup.** Join **always** takes the weighted average
  across contributing cells; it never tests equality and has no "data vs model
  columns" notion. A weighted average of equal values is that value (bar float
  rounding), so raw measurement columns (identical across cells) pass through
  unchanged while inverted model columns (differing per cell) are genuinely blended.
  No column-type metadata, no equality comparison.
- **`NaN` handling:** a `NaN` contributor is excluded and the weights renormalise over
  the remaining non-`NaN` contributors (a value present in only one cell comes through
  as that value); all-`NaN` → `NaN`.
- **Weights (separable bilinear)** from the recorded **core bboxes** (07): for a
  sounding and a contributing cell, the weight ramps **linearly from 1 at that cell's
  own core-bbox edge to 0 at the adjacent cell's core-bbox edge**, as the **product of
  an x-ramp and a y-ramp** (each by the 1-D rule), normalised across the contributing
  cells. A sounding inside a single cell's core (no overlap) has weight 1 there and is
  taken directly. Pure edge overlap reduces to the 1-D ramp (the other axis's ramp is
  1); a corner shared by cells in both axes blends smoothly with no seams.

### 2. Uniform rooted output
After blending, join assembles **one whole `libaarhusxyz.XYZ`** and hands it to
`write_dataset` / `DatasetWriter.write()` — the same uniform rooted, **line-
partitioned** output as the concat path (06). So the grid-cell partitioning is purely
an inversion-compute detour; the canonical downstream shape is always by-flightline.
Join is a whole-survey, **non-fragmentable** process (reads all parts), one fragment
in one batch (01/03) — no execution-layer change.

Join auto-selects branch by input: per-part `core_bbox` present → blend; absent
(line-partitioned) → concat (06). Same process type, two input shapes.

### 3. Fragmentable inversion over cells
Mark the inversion process `fragmentable = True` (03) so a version over a gridded
input fans out **one fragment per cell part**, each inverting its cell (with its
lateral neighbours from the margin) and writing its cell's model as a part +
`index.json` marker (rootless gridded model output). Parallelism (04) runs cells
concurrently — the whole point of SCI, which must be cut up to be tractable; the
store (05) re-inverts only changed cells on a re-run and attaches cells another
in-flight re-run is already computing. `sounding_id` is carried from input
to model output so join can match. No new inversion mechanics — it is exactly a
fragmentable process whose parts are cells instead of flightlines.

### 4. Reader note
A gridded dataset's whole-survey view goes **through a join first** (07's "join to
view whole" state): naive client-side part-merge (02) is invalid for overlapping
parts. After join, the output is line-partitioned and views normally (02 / its root).

## Design decisions to confirm

1. **Branch detection:** gridded-vs-line by presence of per-part `core_bbox` (07).
   Recommend this over a separate flag. Confirm an input mixing both is rejected /
   undefined (shouldn't occur).
2. **Blend implementation home:** in the `join` process `run()` (Python, in
   `aem-processes`), operating on the localized cell parts. Confirm the per-sounding
   gather is keyed purely on `sounding_id` and that model columns to blend are
   "everything that isn't constant across cells" (which the always-blend rule makes
   automatic — no column list needed).
2. **Performance:** blend is `O(duplicated soundings × columns)`; it runs in the pod
   (not the backend). Confirm it fits a single join pod's budget for target survey
   sizes (it reads all cells — the same scale as grid-split's single pass).
3. **sounding-links availability:** gate the whole SCI flow on sounding-links being
   merged (external). Confirm the branch/PR is landed before this plan's
   implementation session.
4. **Which inversion type(s)** become fragmentable (SCI/LCI). Recommend SCI here;
   LCI-over-flightlines may already be fragmentable from the 03 vehicle work —
   confirm scope.

## Validation — full SCI flow against live local deployment

Prereq: 06 + 07 + sounding-links landed.

1. **End-to-end:** import an AEM survey (with `sounding_id` from sounding-links) →
   `grid-split` (overlapping cells, core bboxes) → fragmentable `inversion` (one
   fragment per cell, run in parallel via 04) → `join` (blend) → a rooted,
   line-partitioned model dataset, viewable as a whole (its root).
2. **Blend correctness:** for a sounding in a cell overlap, the joined model value is
   the separable-bilinear weighted average of the per-cell estimates; weight → 1
   approaching a cell's own core-bbox edge and → 0 approaching the neighbour's; a
   single-cell-core sounding is taken directly (weight 1). Raw measurement columns
   come through **unchanged** (equal-value average); `NaN` contributors are excluded
   with renormalised weights.
3. **No seams:** across a corner shared by four cells, the blended field is smooth
   (no discontinuity at cell boundaries).
4. **Re-partition:** output is by-flightline (`parts/<flightline>.*` + root), matching
   the concat path's shape — downstream steps/plots treat SCI and LCI output
   identically.
5. **Parallel + reuse:** a wide run spreads cell fragments across pods (04); a re-run
   after editing input in one cell's area re-inverts only the affected cell(s) (05)
   and re-joins.
6. **Concat regression:** `join` on a line-partitioned (non-overlapping) rootless
   input still concatenates correctly (06) — the blend branch didn't break it.

Pass = import→grid-split→inversion→join yields a correct, seam-free, line-partitioned
rooted model; blend math matches the separable-bilinear spec; concat path intact.

## Affected files

- The `join` process type (06's module) — add the blend branch: `sounding_id` gather,
  separable-bilinear weights from per-part `core_bbox`, NaN-aware renormalised
  weighted average, branch auto-selection; reuse `write_dataset` for the rooted,
  line-partitioned output.
- The inversion process type(s) — declare `fragmentable`; carry `sounding_id` through;
  write per-cell model part + `index.json` marker.
- `frontend/src/datamodel/dataset.js` — after join, gridded output is line-partitioned
  and views normally; keep the pre-join "join to view whole" guard from 07.

## Not doing

- No new identity scheme — `sounding_id` comes from sounding-links (external).
- No change to the uniform rooted/line-partitioned output contract (join always emits
  by-flightline).
- No non-AEM gridding (AEM/XYZ-only, per 07).
