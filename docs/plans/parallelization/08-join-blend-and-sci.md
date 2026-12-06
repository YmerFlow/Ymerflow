# 08 — Join blend branch + SCI end-to-end

## Status

Plan. Completes [join.md](./architecture/join.md) (the blending branch) and wires the
full **spatially-constrained inversion (SCI)** flow. **Not yet implemented.** Depends
on [06](./06-join-concat.md) (the `join` process + rooted output machinery),
[07](./07-grid-split.md) (overlapping gridded parts + per-cell `gridding.bbox`, per
[grid-split.md](./architecture/grid-split.md)), and
the fan-out/reuse/parallelism from
[03](./03-fanout-and-rootless-output.md)–[05](./05-fragment-reuse.md). **No external
dependency** — overlap duplicates are matched by `(line_id, xdist)`, already in the
data.

## Goal

1. Add `join`'s **blend** branch: reconcile the soundings duplicated across
   overlapping cells into one whole survey, by **log-linear weighted average** keyed on
   `(line_id, xdist)`, re-partitioned by flightline.
2. Mark the **inversion** process **fragmentable** so it maps one fragment per cell
   part (parallelism + reuse from 03–05 apply unchanged).
3. Validate the end-to-end SCI flow: **import → grid-split → inversion → join**.

## Today after 06/07 (confirmed / expected)

- `join` (06) produces a rooted, line-partitioned dataset from a **non-overlapping**
  rootless input by concatenation, via `DatasetWriter.write()`.
- `grid-split` (07) produces a **rootless gridded** dataset: parts
  `parts/cell_<i>_<j>` with a per-part `gridding.bbox` and carried-through `(line_id, xdist)`.
- Fan-out (03) maps a fragmentable process over input parts; with cell parts as
  input, an inversion fans out one fragment per cell. Parallelism (04) spreads them;
  reuse (05) re-runs only changed cells.

## Design

### 1. `join` blend branch (join.md "Blending overlapping parts")
When the input is **gridded** (overlapping cell parts — detectable by the presence of
per-part `gridding.bbox` from 07), join must **blend** rather than concatenate:

- **Match duplicates by `(line_id, xdist)`** — a stable per-sounding key already in the
  data (flightline id + downline distance), carried **verbatim** through split and
  inversion, so a sounding duplicated into N cells has identical `(line_id, xdist)` in
  each. For each `(line_id, xdist)`, gather every cell's row for that sounding. No
  external identity feature; match is exact because split copies the rows verbatim (if
  `xdist` must be derived, derive it deterministically *before* split so duplicates
  stay bit-identical).
- **Always blend — no separate dedup, log-linear.** Join **always** takes the
  **log-linear weighted average** — a **linear interpolation of the log of the values**
  (weighted mean of `log(value)`, exponentiated back) — across contributing cells, for
  data and models alike; it never tests equality and has no "data vs model columns"
  notion. A (log-)weighted average of equal values is that value (bar float rounding),
  so raw measurement columns (identical across cells) pass through unchanged while
  inverted model columns (differing per cell) are genuinely blended in log space (the
  right space for geophysical quantities spanning orders of magnitude). No column-type
  metadata, no equality comparison. (Define non-positive/zero handling under `log` at
  build time.)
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

Join auto-selects branch by input: per-part `gridding.bbox` present → blend; absent
(line-partitioned) → concat (06). Same process type, two input shapes.

### 3. Fragmentable inversion over cells
Mark the inversion process `fragmentable = True` (03) so a version over a gridded
input fans out **one fragment per cell part**, each inverting its cell (with its
lateral neighbours from the margin) and writing its cell's model as a part +
`index.json` marker (rootless gridded model output). Parallelism (04) runs cells
concurrently — the whole point of SCI, which must be cut up to be tractable; the
store (05) re-inverts only changed cells on a re-run and attaches cells another
in-flight re-run is already computing. `(line_id, xdist)` is carried from input
to model output so join can match. No new inversion mechanics — it is exactly a
fragmentable process whose parts are cells instead of flightlines.

### 4. Reader note
A gridded dataset's whole-survey view goes **through a join first** (07's "join to
view whole" state): naive client-side part-merge (02) is invalid for overlapping
parts. After join, the output is line-partitioned and views normally (02 / its root).

## Design decisions to confirm

1. **Branch detection — CONFIRMED: by presence of the per-part `gridding` block.**
   Parts carry `gridding.bbox` (07) → gridded → **blend**; absent → line-partitioned →
   **concat**. Self-describing from the manifest, no separate flag. Mixed input is
   **rejected/undefined** — a dataset comes from one splitter, so it can't occur.
2. **Blend home + function — CONFIRMED.** The blend is part of the **`join` process
   `run()`** (Python, `aem-processes`), on the localized cell parts — **never the
   backend**. Per-sounding gather keyed purely on **`(line_id, xdist)`**; **always-blend
   every column** (no "data vs model" list — identical columns come through unchanged).
   The blend function is **log-linear: a linear interpolation of the log of the values**
   (weighted mean of `log(value)`, exponentiated back), for data and models alike — the
   right space for geophysical quantities spanning orders of magnitude. (Implementation
   note: define the handling of non-positive/zero values under `log` at build time.)
3. **Performance — CONFIRMED: single job pod, memory-light.** Join runs in **one job
   pod** and is **cheap next to inversion**: its **RAM is O(cell size)** (it works
   cell-wise — a cell plus its overlap neighbours, never the whole survey resident) and
   its **CPU/time is O(cell size × nrcells)** = linear in the survey. Contrast
   inversion, which is **O(N²) in both RAM and time** for anything inverted in one go —
   the reason grid-split exists. A single pod is safe at any survey size (a cell fits a
   pod by construction, since inversion already requires it); no sharding, no "survey
   outgrows the join pod" concern.
4. **No external dependency — CONFIRMED.** Join matches overlap duplicates by
   `(line_id, xdist)` (already in the data, carried verbatim), so the SCI flow does
   **not** depend on the sounding-links feature. The only requirement is that
   `(line_id, xdist)` be present/derivable and carried unchanged through split and
   inversion (confirm `xdist` is available in the vehicle's data, or derived
   deterministically before split).
5. **Inversion params are opaque to split/merge — CONFIRMED.** SCI vs LCI (and every
   other inversion parameter) is **invisible to grid-split and blend-join** — they only
   repartition and blend soundings, never branching on what the inversion does. Making
   an inversion **fragmentable** is just the generic parts-mode capability (07 #1 / 03):
   fed a **gridded** input it runs one fragment per cell, fed a **line-partitioned**
   input it runs one per flightline — the same fan-out either way. So 08 wires the
   gridded *flow* (split → fragmentable inversion → blend); the inversion you run in it
   is any inversion, its SCI/LCI config its own concern. "Which inversion type" is
   therefore not a split/join decision.

## Validation — full SCI flow against live local deployment

Prereq: 06 + 07 landed.

1. **End-to-end:** import an AEM survey (with `(line_id, xdist)` present in the data) →
   `grid-split` (overlapping cells, core bboxes) → fragmentable `inversion` (one
   fragment per cell, run in parallel via 04) → `join` (blend) → a rooted,
   line-partitioned model dataset, viewable as a whole (its root).
2. **Blend correctness:** for a sounding in a cell overlap, the joined model value is
   the separable-bilinear **log-linear** weighted average of the per-cell estimates
   (weighted mean of `log(value)`, exponentiated back); weight → 1 approaching a cell's
   own core-bbox edge and → 0 approaching the neighbour's; a single-cell-core sounding
   is taken directly (weight 1). Raw measurement columns come through **unchanged**
   (equal-value average); `NaN` contributors are excluded with renormalised weights.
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

- The `join` process type (06's module) — add the blend branch: `(line_id, xdist)` gather,
  separable-bilinear weights from per-part `gridding.bbox`, NaN-aware renormalised
  **log-linear** weighted average (weighted mean of `log(value)`, exponentiated back),
  branch auto-selection; write the rooted, line-partitioned output.
- The inversion process type(s) — declare `fragmentable`; carry `(line_id, xdist)` through unchanged;
  write per-cell model part + `index.json` marker.
- `frontend/src/datamodel/dataset.js` — after join, gridded output is line-partitioned
  and views normally; keep the pre-join per-cell-only behaviour from 07 (naive
  whole-merge disabled for overlapping parts).

## Not doing

- No new identity scheme and **no external dependency** — overlap duplicates are
  matched by `(line_id, xdist)` already carried in the data.
- No change to the uniform rooted/line-partitioned output contract (join always emits
  by-flightline).
- No non-AEM gridding (AEM/XYZ-only, per 07).
