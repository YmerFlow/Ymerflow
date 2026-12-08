# Join process

Part of the survey-parallelization architecture. The **join** process takes a
rootless dataset and produces a rooted one — it is the only thing that writes a
real whole-survey file. This document specifies what it produces and how it
blends. It is referenced by the parallelization plan; it is not itself a plan.

See also [`rootless-datasets.md`](./rootless-datasets.md) (why output is rootless
and when a join is needed) and the grid-split process (which produces the
overlapping parts join blends — its own doc).

## Output shape (uniform)

Join always produces a normal **rooted, line-partitioned** dataset — root files
plus `parts/<flightline>.*` — regardless of how the input was partitioned:

- **Line-partitioned input** (non-overlapping): join is a trivial concatenation
  of the parts into the whole; the line parts are unchanged.
- **Gridded input** (overlapping cells): join blends the overlaps into one whole
  survey (below) and then re-partitions by flightline.

In both cases the output is built by assembling one whole `libaarhusxyz.XYZ` and
handing it to the existing `write_dataset`, which already writes the root files,
the per-flightline parts (via `split_by_line`), stats and geometry
(`deps/aem-processes/aem_processes/dataset_utils.py`). So the grid-cell
partitioning is purely an inversion-compute detour; the canonical downstream
shape is always by-flightline.

Join's merge does **not** carry the internal `apply_idx` bookkeeping column through
to the joined output (all real data columns, `layer_data` and the sounding count are
preserved). `apply_idx` is transient and positional — the per-line edit flow (plan 09)
rebuilds per-line diffs against each part, and any later edit recomputes it — so a
joined dataset carrying none is benign.

Join is a **whole-survey process** — it reads all parts — so it is not
fragmentable; it is an ordinary single-fragment process. It is nonetheless
**memory-light and cheap**: it works cell-wise, so RAM is `O(cell size)` (a cell plus
its overlap neighbours, never the whole survey resident) and CPU/time is
`O(cell size × nrcells)` — linear in the survey, trivial next to the per-cell
inversions (which are `O(N²)` in RAM and time, the reason the survey is gridded at
all). One job pod suffices at any survey size.

## Blending overlapping (gridded) parts

A sounding that fell in the overlap between cells was duplicated into each
neighbouring cell, and the inversion produced a *separate model estimate* per
cell (different lateral neighbours). Join reconciles those duplicates.

### Matching duplicates

Duplicates are matched by **`(line_id, xdist)`** — flightline id + downline distance,
a stable per-sounding key **already present in the data** and carried forward unchanged
through split and inversion, so a sounding duplicated into several cells has an
identical pair in each. **No external feature is required** (no survey-global
`sounding_id`): the match is exact because split copies the rows verbatim; if `xdist`
is not already present it is derived deterministically before split. Join invents no
identity of its own.

For each `(line_id, xdist)`, join gathers every cell's row for that sounding.

### Always blend — there is no separate dedup

Join **always** takes **one uniform blend** across the contributing cells — the
**signed-log-magnitude geometric mean** — for data and models alike. It never tests
for equality and has **no notion of "data columns" vs "model columns"** (no
column-type metadata, no dataset-mime split). This is correct uniformly: a geometric
mean of equal values is that value (bar float rounding), so the raw measurement
columns — identical across cells — come through unchanged, while the inverted model
columns — differing between cells — are genuinely blended. The mean is taken on the
**magnitude in log space** (the right space for geophysical quantities that span
orders of magnitude, e.g. resistivity/conductivity, where it is reciprocal-invariant
under ρ↔σ) and the **sign** is carried separately, because EM/synthetic data is
signed — it has IP/late-time negatives and crosses zero — so a plain `log` (undefined
on negatives/zero) would corrupt real data and a linear mean is wrong for an
exponential response.

The rule, computed **per (sounding × column)** over the contributing cells' weighted
values `(wᵢ, vᵢ)`:

1. **Drop every `NaN`/non-finite contributor** (no-data).
2. **If any finite nonzero contributor remains**, blend those — dropping the exact
   `0`s:
   - **same sign** → `sign · exp( Σ w·ln|v| / Σ w )`, the signed geometric mean, with
     `sign` the common sign and the weight sum taken over exactly the kept nonzero
     contributors (this *is* the renormalisation over survivors). For an all-positive
     column this is the plain log-linear weighted mean.
   - **mixed signs** in the same cell → **`NaN`** (no meaningful magnitude mean across
     a sign change).
3. **Else** (no finite nonzero contributor) → **`0`** if any contributor was exactly
   `0`, otherwise **`NaN`**.

The two non-finite/zero sentinels therefore mean: **`NaN` = no-data** (always dropped;
a value present in only one cell comes through as that one value; all-`NaN` → `NaN`),
and **`0` = a real measured zero** that neither collapses nor NaN-poisons the
geometric mean (it is dropped from the magnitude mean whenever a nonzero contributor
survives, and only surfaces as `0` when it is the only kind of real value present).
This is why producers should write `NaN`, not `0`, for no-data (masked / below-DOI /
out-of-range cells) — see grid-split / inversion / processing — so the blend never has
to guess whether a `0` is no-data or a genuine zero.

### Weights

Weights come from the **core bbox** each cell recorded at split time, expressed
in the dataset's CRS (its UTM zone), together with the margin halo `d`. Grid-split
**tiles** the cores (`core = [i·S,(i+1)·S]`), so adjacent cores share a boundary and
each cell's margin reaches `d` into the neighbour's core: around every shared core
boundary there is an **overlap band of width `2d`** in which both neighbours hold the
sounding. The weight ramps **linearly across that overlap band** — `1` where the
sounding is `d` inside this cell's own core boundary (the onset of the band, i.e. the
edge of the exclusive core), **`0.5` exactly on the shared boundary**, and `0` where
it is `d` past the boundary (the far edge of the band, the cell's membership edge).
Outside the band, deep in a cell's exclusive core, the weight is `1`; a sounding
inside a single cell's core (no neighbour) is taken directly. (The earlier phrasing
"1 at own core edge → 0 at adjacent core edge" is degenerate for tiled cores, whose
core edges coincide; the ramp is across the `2d` band straddling the shared boundary.)

In two dimensions this is **separable bilinear**: the weight is the product of an
x-ramp and a y-ramp, each the 1-D overlap-band ramp above on its axis, and the
resulting per-cell weights are normalised across the cells contributing to the
sounding. Because each neighbour's ramp is the complement of this one across the
band (they meet at `0.5` on the boundary), the normalised blend is seamless and
symmetric. On a pure edge overlap (neighbours along one axis only) the other axis's
ramp is `1`, so this reduces exactly to the 1-D ramp; through a corner shared by
cells in both axes it blends smoothly with no seams. With `d = 0` (hard cells, no
overlap) each ramp is a plain in-core indicator — weight `1` inside the core, `0`
outside — so there is nothing to blend.

## Dependencies

- **`(line_id, xdist)`** present on each sounding and carried through unchanged (for
  matching duplicates) — already in the data, **no external feature**.
- The **grid-split** process for the recorded per-cell core bboxes (the blend
  geometry) — see its doc.
