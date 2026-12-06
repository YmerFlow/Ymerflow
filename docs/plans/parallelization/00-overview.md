# Survey parallelization — plan sequence

This folder breaks the [parallelization architecture](./architecture/index.md) into a
**series of independently shippable plans**. Each plan is built on top of the ones
before it, and each is designed so that **after it lands the whole system still
works end-to-end** — you can stop after any plan and production is fine. No plan
depends on a later plan to be correct.

The architecture docs in [`architecture/`](./architecture/) are the reference
("what" and "why"); these numbered files are the implementation plans ("how", in
what order, how to validate). Read the architecture doc a plan cites before
implementing it. Start with [fragment-store.md](./architecture/fragment-store.md):
fragments are entries in a **content-addressed store** (keyed by code + params +
input URLs), a `ProcessVersion` is a **manifest** of keys, and a re-run resolves each
key to **link / attach / launch**. 01–04 build the execution model up to that store;
**05 introduces it** (identity, layout, resolution, retryable failure, concurrent
re-runs).

## The ordering and why each step is safe

| # | Plan | What it adds | Why it doesn't break anything |
|---|------|--------------|-------------------------------|
| 01 | [execution-model-fragments-and-batches](./01-execution-model-fragments-and-batches.md) | `VersionFragment` + `Batch` DB models; version→batch→Job wiring; version state **derived** from fragments | Pure refactor: every version is one root fragment in one batch = one Job, **byte-identical external behaviour** to today |
| 02 | [rootless-reader-support](./02-rootless-reader-support.md) | Frontend + backend tolerate a dataset with **no root file** (assemble "all" from parts; nullable `url`) | No producer emits rootless datasets yet; on today's rooted datasets every path is unchanged. Validated with a synthetic rootless fixture |
| 03 | [fanout-and-rootless-output](./03-fanout-and-rootless-output.md) | **Fragmentable** processes: fan out one fragment per input part, pod loops fragments, each writes its slice + an atomic per-fragment `index.json` marker, backend merges → rootless dataset | Opt-in per process type; non-fragmentable processes keep the single-root-fragment path from 01. Rootless output is already viewable thanks to 02 |
| 04 | [parallelism-batching](./04-parallelism-batching.md) | `parallelism` knob: spread launchable fragments across `min(P, n)` pods; cancel all batches; deadline scaling | `P` defaults to 1 = one pod looping all fragments = exactly 03's behaviour |
| 05 | [fragment-reuse](./05-fragment-reuse.md) (**content-addressed store**) | Content-key fragment store: resolve each fragment **link / attach / launch**; relocate output to `fragments/{hash}/`; **retryable FAILED**; **link-don't-copy** so a 2-line edit reruns 2 fragments, and a re-run started mid-flight **attaches** in-flight fragments | Missed reuse is always safe (it only ever recomputes); with the store empty you get 03's "launch every fragment" behaviour. See [fragment-store.md](./architecture/fragment-store.md) |
| 06 | [join-concat](./06-join-concat.md) | `join` process: rootless → rooted for **line-partitioned** (non-overlapping) datasets (trivial concat) | New opt-in process type; closes the "can't export / feed a whole-survey consumer a rootless dataset" gap |
| 07 | [grid-split](./07-grid-split.md) | `grid-split` process: repartition a survey into overlapping UTM cells, record per-cell core bbox | New opt-in process type; produces a rootless *gridded* dataset (viewable per-part; whole-survey view waits for 08's blend) |
| 08 | [join-blend-and-sci](./08-join-blend-and-sci.md) | `join`'s blend branch (match overlap duplicates by `(line_id, xdist)`, log-linear separable-bilinear blend); mark inversion fragmentable; full SCI flow | Extends the existing `join` with the overlapping-input branch; LCI/processing flows untouched; no external dependency |
| 09 | [manual-edits-as-parts](./09-manual-edits-as-parts.md) | Manual edit becomes a **dataset with one diff part per line** (via a new parts-map dataset-construction endpoint, frontend-driven reuse/replace/revert); delivers the edit-a-line / re-run-partial / edit-another-mid-flight scenario | Builds on 03+05; a single-file `diff` still works (forward-only), just without per-line reuse |

## External dependency

**None.** Join's blend (08) matches overlap-duplicated soundings by their
**`(line_id, xdist)`** — a stable per-sounding key already present in the data and
carried verbatim through split and inversion — so there is **no dependency on the
sounding-links feature**. Every plan (01–09) can proceed on its own prerequisites.

## Two natural stopping points

- **After 05 (+ 09)** the *fast-iteration* win is fully delivered for LCI/processing:
  big surveys run as content-addressed per-flightline fragments, and once the
  manual-edit flow is reshaped into per-line parts (09) a one-line edit recomputes one
  fragment, re-runs started mid-flight **attach** rather than recompute, failed
  fragments **retry in place**, and `join` (06) persists a root when you need to
  export. This is the whole "processing / LCI by flightline" flow from the
  architecture. (05 makes fragments reuse-aware; 09 makes the edit input per-line so
  that reuse actually triggers on a line edit — 09 depends on 03+05 and can land any
  time after 05.)
- **After 08** the *spatial* (SCI) flow is delivered: import → grid-split → parallel
  per-cell inversion → blend-join.

## A note on sequencing 03/04/05

04 (parallelism) and 05 (the content-addressed store) are both layered on 03 and are
**independent of each other** — they can be built in either order or in parallel. 04
distributes whatever launchable set exists across pods; 05 decides that set (link /
attach / launch), relocates output into the store, and adds retry — neither needs the
other. The numbering reflects a suggested order (parallelism is smaller and more
isolated; the store is subtler), not a hard dependency. Each plan states its real
dependencies explicitly.

## Design decisions still open

Per the repo workflow (CLAUDE.md rule 2), each plan carries a **"Design decisions to
confirm"** section. Those must be settled with the operator before that plan's
implementation session begins; the architecture docs resolve most of them already and
are cited inline.
