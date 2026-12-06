# Survey parallelization — architecture

These documents describe the architecture for processing and inverting surveys
**by fragment** instead of all at once, so that large surveys become tractable
and small edits become fast. They are reference docs cited by the
parallelization plan; they are not themselves a plan.

## The problem

A survey is one dataset, and today a process runs it as a single job producing a
single output. Two pains follow: big surveys are too **big** to invert at once
(memory and CPU grow supralinearly with survey size), and iterating is too
**slow** — change one flightline and the whole survey reprocesses (~20 min for a
one-line edit).

## The idea

A dataset is already fragmented on disk: its `parts` (for AEM, one per
flightline). A **fragmentable process** runs per part — one **version fragment**
per part — which buys two things:

- **parallelism** — all fragments can run at once (the win for inversion, which
  must be cut up to be tractable at all);
- **reuse** — on a re-run, only the fragments whose input actually changed
  recompute; the rest are linked, not copied (the win for fast iteration).

A fragment is not owned by the version that requested it: it is an entry in a
**content-addressed fragment store**, keyed by a hash of its code + parameters +
input-part URLs. A re-run resolves each fragment against the store — **link** a
finished result, **attach** to one another run is already computing, or **launch**
a new one — so two re-runs of the same survey cooperate instead of clobbering,
and a re-run started while a previous one is still in flight reuses its in-flight
fragments rather than recomputing them. A `ProcessVersion` becomes a **manifest**
over this store.

Crucially, fan-out granularity (one fragment per part, for reuse) is **decoupled**
from execution concurrency. The user supplies a **`parallelism`** value in the
process's resource request — the number of pods to spread the run across — and the
coordinator **batches** the fragments that must run into that many pods, each pod
running its fragments **sequentially**. So a 200-flightline survey can run as 200
pods on a wide cluster or a handful of fat looping pods on a narrow one, without
changing the part structure or the reuse behaviour. Pod size (CPU/memory) is set
separately and is unaffected by batching, since sequential execution means a pod's
peak footprint is a single fragment.

Fragment output is **rootless** (parts, no whole-survey file), so a one-line edit
never pays a whole-survey cost. Whole-survey views are assembled on demand by
readers; a real whole-survey file is produced only by an explicit **join**.
Spatial decomposition for laterally-constrained inversion is done by a
**grid-split** that cuts the survey into overlapping cells, which join blends
back together.

## The two end-to-end flows

```
Processing / LCI inversion (by flightline):
    import → process  (map over line parts; reuse unchanged; rootless out)
             └─ view: readers assemble from parts;  export/whole-survey: join

SCI inversion (spatial):
    import → grid-split → inversion → join
             (overlapping   (map over   (blend overlaps → root →
              cell parts)    cell parts   re-split by flightline)
                             in parallel)
```

A non-fragmented process is the degenerate case: one version fragment over the
whole dataset (the root part), in a single batch (one pod, `parallelism = 1`),
producing a normal rooted dataset — today's behaviour, unchanged.

## The documents, in reading order

1. [`fragment-store.md`](./fragment-store.md) — the foundation: fragments are
   entries in a **content-addressed store** keyed by code + params + input URLs,
   not owned by a version; a version is a **manifest** of keys; re-runs resolve
   each key to **link / attach / launch**; **FAILED is retryable**; the
   `fragments/{hash}/{batch_id}/…` + `index.json` layout; why status lives in the
   DB and not in a blob; and how existing processes/versions migrate (forward-only,
   metadata-only). Read this first — the two docs below are restated in its terms.
2. [`version-fragments.md`](./version-fragments.md) — the execution model: the
   `VersionFragment` unit (identity/reuse) vs the **batch** (execution), the
   user-set `parallelism` knob that packs fragments into a bounded number of
   sequential-looping pods (Kueue-parallelised), fan-out over parts, rootless
   output assembled by a recursive `info.json` merge, artifact-derived fragment
   state, per-batch billing, failure-as-new-version. The foundation the rest
   builds on.
3. [`reuse.md`](./reuse.md) — which fragments run vs link vs attach: URL-identity
   change detection, the content-key resolution rule, the union fragment universe,
   link-don't-copy.
4. [`rootless-datasets.md`](./rootless-datasets.md) — what a rootless dataset is,
   where the whole survey is assembled (readers, on demand), and the `info.json`
   reference used for dataset inputs.
5. [`grid-split.md`](./grid-split.md) — UTM-aligned fixed square cells with a
   margin halo, no empty cells, per-cell `gridding.{bbox,margin}` recorded for the
   blend.
6. [`join.md`](./join.md) — rootless → rooted: match duplicates by `(line_id, xdist)`
   (already in the data, no external feature), always blend **log-linearly**
   (separable-bilinear weights from the core bboxes; weighted mean of log values),
   re-partition by flightline.

## Implementation note to carry forward (post-build)

Reuse rests on an unenforced invariant: **every place that hand-constructs a
multi-part dataset must link unchanged parts by reusing their prior URL, and mint
new URLs only for parts whose content actually changed** (see [`reuse.md`](./reuse.md),
"URL identity is content identity"). Fragmentable *process* outputs get this for free
— reuse is coordinator-driven (a fragment's content key resolves to its existing store
entry), so a `run()` never decides to link. The hand-constructed cases are: a
**whole-dataset process that passes parts through** (e.g. `join`'s concat path — its
`run()` copies the input's part URLs into its output manifest, a trivial string copy),
and the **manual-edit dataset**, built frontend-side via the dataset-construction
endpoint by choosing which part URLs to reuse. A place that instead re-mints fresh
URLs for unchanged parts stays *correct* (missed reuse is always safe) but silently
becomes a reuse barrier downstream — the fast-iteration win quietly evaporates with
nothing to flag it.

This is **easy to check by reading the code** (does it copy-forward prior URLs for
untouched parts?) but **hard to enforce deterministically at runtime** (proving two
differently-URL'd outputs are byte-identical is exactly the hashing the design
avoids). So it is not a build-time task: **add a note to `CLAUDE.md`** recording the
invariant as a review-time check, pointing at the **dataset-construction endpoint and
its frontend callers** (the manual-edit path) and any whole-dataset pass-through
process — **not** a shared SDK helper (none is needed; linking is always a manifest URL
copy).

## External dependency

- **None.** Join matches the soundings duplicated across overlapping cells by their
  **`(line_id, xdist)`** (flightline id + downline distance) — already present in the
  data and carried through split and inversion unchanged — so no survey-global
  `sounding_id` and no external sounding-links feature is needed.
