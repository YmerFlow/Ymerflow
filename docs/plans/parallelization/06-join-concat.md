# 06 — Join process (concatenation path)

## Status

Plan. Implements the non-overlapping half of
[join.md](./architecture/join.md) and the "where the whole survey gets persisted"
part of [rootless-datasets.md](./architecture/rootless-datasets.md). **Not yet
implemented.** Depends on [03](./03-fanout-and-rootless-output.md) (rootless
datasets exist). **No dependency on sounding-links** (the concat path doesn't match
duplicates). The **blend** branch for overlapping/gridded input is
[08](./08-join-blend-and-sci.md).

## Goal

Add a **`join`** process type that takes a **rootless** dataset and produces a normal
**rooted, line-partitioned** one — the only thing that writes a real whole-survey
file. This closes the gap opened in 03: a fragmentable process's rootless output can
now be **exported** and **fed to a non-fragmented whole-survey consumer**. This plan
covers only **line-partitioned (non-overlapping)** input, where join is a trivial
concatenation of the parts into the whole.

## Today after 03 (confirmed)

- A fragmentable process emits a **rootless** dataset (parts, no `root.*`), viewable
  via 02's client-side merge. There is **no persisted root**, so:
  - "download the whole survey" (the `url`/export affordance) has nothing to point at
    (`Dataset.url` is null — 02);
  - a non-fragmented whole-survey consumer (a step that `msgpack.load`s the entire
    input) can't narrow its input to a root part that doesn't exist
    (rootless-datasets.md "Processes").
- `DatasetWriter.write()` already assembles root + parts + info.json from a whole
  `libaarhusxyz.XYZ` (`dataset_utils.py:78-83`), splitting by line via
  `split_by_line` (`write_parts:199-210`). The frontend XYZ merge constructor
  (`libaarhusxyz.js:_mergeXYZObjects:188`) is the client analogue.

## Design

### Output shape (uniform)
Join **always** produces a rooted, line-partitioned dataset — `root.*` plus
`parts/<flightline>.*` — regardless of input partitioning (join.md "Output shape").
It builds **one whole `libaarhusxyz.XYZ`** and hands it to the existing
`write_dataset` / `DatasetWriter.write()`, which already writes the root files, the
per-flightline parts (`split_by_line`), stats, and geometry. So the canonical
downstream shape is always by-flightline; any non-line partitioning (grid cells, 08)
is a pure inversion-compute detour that join undoes.

### This plan: line-partitioned input = concatenation
For a rootless **line-partitioned** input (the output of a fragmentable processing/
LCI step), join is a **trivial concatenation**: read the parts, merge them into one
`XYZ` (the parts are non-overlapping, so no blending), and `write_dataset`. The line
parts are unchanged on the way out; join only adds the root (and re-emits parts
identically, or links them — see decisions).

Join is a **whole-survey process** (it reads all parts), so it is **not
fragmentable** — an ordinary single-fragment process (one `root` fragment, 01). Its
`run()` reads every part of the input (via the input `info.json` manifest, 03) and
writes a normal rooted dataset. In the fragment/batch model it is one fragment in one
batch that writes a full `info.json` (the existing `DatasetWriter.write()` path),
i.e. the non-fragmentable path from 01/03 — nothing new in the execution layer.

### Reference + registration
- Register `join` as a process type (entry point `ymerflow.process_types`) with a
  schema whose input is `x-format: dataset` (the rootless input, referenced by its
  `info.json` URL — 03).
- Its output is a rooted dataset, so `Dataset.url` is non-null again and export /
  whole-survey consumers work.

## Design decisions to confirm

1. **Parts — CONFIRMED: link (copy URLs), write only the root.** On the concat path the
   input's line parts are unchanged, so join's `run()` writes the new root and an
   `index.json` whose `parts` map **copies the input's part URLs verbatim** (a trivial
   string copy — not a coordinator/SDK task, just what this whole-dataset process emits
   in its own manifest); only the root is newly written. This is *less* work than
   re-serialising (the parts aren't rewritten at all; the root is O(survey) either way)
   and keeps part-URL stability for anything that later consumes join's output per
   line. No producer-side SDK helper is involved.
2. **How join reads/merges parts — CONFIRMED (sound design).** Read parts via the input
   `info.json` manifest + `localize_urls` (the standard machinery), merge with
   `libaarhusxyz`'s multi-XYZ merge (Python side, analogous to the frontend
   `_mergeXYZObjects`) to assemble one whole `XYZ`, then write the root. Only
   open item is a **code check at implementation**: confirm that multi-XYZ merge exists
   Python-side (add it if not) — not a design decision.
3. **Viewing — CONFIRMED: the UI visualizes whatever it can; join is never a view
   step.** The UI renders what a dataset's type supports, rootless or not; **join and
   split are ordinary process types** the user runs for their own purpose (persist a
   rooted / blended / repartitioned dataset), not UI-mandated prerequisites for
   viewing. For line-partitioned rootless data, 02's client-side merge already shows the
   whole; for gridded (overlapping) data the current viz can't show a correct whole
   (naive merge double-counts), so the UI simply shows what it can (per-part) — a
   property of the **dataset type's visualization capability that can evolve** (a
   future type/change could whole-visualize a gridded rootless dataset directly), not a
   hard "must join first" rule. You run join to get a persisted root (export / feed a
   non-fragmented whole-survey process) or a blended whole (gridded), for its own sake.

## Validation — against live local deployment

Prereq: 03 landed (a fragmentable process producing rootless line-partitioned
output).

1. **Rootless → rooted:** run a fragmentable processing step on a multi-flightline
   survey → rootless output; run `join` on it → a rooted dataset with `root.*` +
   `parts/<flightline>.*` and a non-null `url`.
2. **Whole-survey equivalence:** the joined root, viewed as a whole, matches the
   rootless input assembled client-side (02) — same soundings, same columns, same
   geometry (concat is lossless for non-overlapping parts).
3. **Export works:** export the joined dataset (project export / download) → the root
   file is present and complete (the rootless input could not be exported this way).
4. **Feed a whole-survey consumer:** point a non-fragmented step that reads the whole
   survey at the joined (rooted) dataset → it runs (narrowing to the root part now
   succeeds); pointing it at the rootless input still (correctly) has no root part.
5. **Regression:** a normal rooted dataset is unaffected; running `join` on an
   already-rooted/line dataset is a no-op-shaped pass (still produces a valid rooted
   output).

Pass = rootless line-partitioned input becomes an exportable, whole-survey-consumable
rooted dataset identical in content to the client-merged whole.

## Affected files

- New process type `join` — likely `deps/aem-processes/aem_processes/join_process.py`
  (confirm module home), registered in the package's `ymerflow.process_types` entry
  points.
- `setup.py` / the aem-processes package entry points — register `join`.
- Writes the **root** via `dataset_utils` (the root-writing path of `DatasetWriter`),
  then emits an `info.json` whose `files` is the new root and whose `parts` map
  **copies the input manifest's part URLs verbatim** (decision 1 — link, don't
  re-serialise). Reuses `localize_urls` + the input `info.json` manifest (03) to read
  the parts for building the root. This is a small writer path ("write root + reference
  these part URLs"), not the full `write_dataset` (which would needlessly rewrite the
  parts).

## Not doing

- **No blend** — overlapping/gridded input is [08](./08-join-blend-and-sci.md); this
  plan handles only non-overlapping line parts (a plain concat would double-count
  overlaps, which only gridded input has).
- No `grid-split` (→ [07](./07-grid-split.md)).
- No `sounding_id` matching (not needed for non-overlapping concat).
