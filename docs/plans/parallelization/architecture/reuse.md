# Fragment reuse & change detection

Part of the survey-parallelization architecture. This document specifies **how a
re-run of a fragmentable process decides which fragments to recompute and which
to reuse from the content-addressed fragment store**. It is referenced by the
parallelization plan; it is not itself a plan.

Related architecture docs (siblings): the [content-addressed fragment
store](./fragment-store.md) (the foundation — fragment identity, the link / attach
/ launch resolution, retryable failure, on-disk layout), the version-fragment
execution model, rootless datasets and reader-side root reconstruction, and the
grid-split and join process types. This document assumes those concepts but only
defines reuse; the store doc is the authority for how the reuse decision is
represented and resolved.

## Context

A dataset is already fragmented on disk: `info.json` carries `parts`, an open map
keyed by part name (for AEM, one part per flightline), each part pointing at its
own files. See `docs/architecture/storage.md` and
`deps/aem-processes/aem_processes/dataset_utils.py`.

A **fragmentable process** runs per part rather than per whole dataset. Its
version fans out into one **version fragment** (the unit of identity and reuse;
see the version-fragment execution model) per part; fragments reuse unchanged
results across re-runs. A part, and — for AEM — a flightline, are the same thing;
a version fragment is what produces one part.

Reuse operates purely at the fragment level and is **orthogonal to execution
batching**: whether the runnable fragments are spread over many pods or packed
into a few sequential-looping pods (the `parallelism` knob; see the execution
model) changes nothing here. Reuse decides *which* fragments run; batching only
decides *how many pods* they run on. This document is only about the former.

The goal of reuse: when the user changes one thing (e.g. edits two flightlines),
only the affected fragments recompute; the rest are **linked, not copied** — the
new version references an existing store entry's output bytes in place (a prior
run's, not necessarily the immediately previous version's).

## The fragment universe

A fragmentable process loops over the **union of part names across all of its
dataset-valued parameters**. Each such parameter is a dataset aligned to the
others **by part name** (a slug such as a flightline id — name matching, not
content or position). A parameter may be a subset of the full part set; a part
absent from a parameter is treated as **empty** for that parameter.

Part names (the slugs) are assigned by the **process SDK**, not hand-chosen by
individual processes — the same SDK machinery that already owns dataset
directory-tree layout and upload. Because every producer slugs a given flightline
through one shared code path, part names are aligned across inputs **by
construction**: no process names its own parts, so two producers cannot disagree
on a flightline's slug and silently break the union. Alignment is an SDK
guarantee, not a per-process convention to be re-established and checked.

Consequently a version fragment may receive an empty part for some of its inputs
(e.g. a flightline with no manual edit gets the edit parameter empty for that
part). "A part may be empty for any given input" is part of the contract a
fragmentable process's `run()` must handle; what empty means is the process
author's decision.

## URL identity is content identity

Storage is write-once by convention: every produced file gets a fresh,
unique URL and is never overwritten (UUID dataset dirs under versioned paths; see
`docs/architecture/storage.md`). Therefore, for any two parts,

> **same URL ⟺ same bytes.**

This signal is consumed two ways, and the difference matters:

- **Fragmentable process outputs — reuse is coordinator-driven, not
  producer-driven.** A fragmentable `run()` only ever writes its *own* part; it
  never inspects prior versions and never decides "this part is unchanged, link
  it". Reuse happens one level up — the coordinator resolves each fragment's
  content key against the store and, on a `DONE` hit, references that entry's
  output URLs directly (see [`fragment-store.md`](./fragment-store.md)). So an
  unchanged fragment is simply never re-run, and no producer-side "emit the prior
  URL" step exists.
- **Hand-constructed multi-part datasets — the producer links by URL.** Where a
  dataset is assembled by hand rather than by a fragmentable fan-out, the code that
  builds it **must link unchanged parts by reusing their prior URL** and mint new
  URLs only for parts whose content actually changed. The two cases are a
  **whole-dataset process that passes parts through** (e.g. `join`'s concat path,
  whose `run()` copies the input's part URLs verbatim into its output manifest) and
  the **manual-edit dataset**, built frontend-side via the dataset-construction
  endpoint by choosing which part URLs to carry forward.

A linked part keeps the **original producer's URL** (where the bytes were first
written); it is not rewritten under the new dataset's prefix, and it is never a
"see previous version" indirection. The new `info.json` simply lists the prior URL.

Because of this, URL stability propagates through the whole DAG: editing two
flightlines changes exactly two URLs in the edit dataset, which flips exactly two
fragments in the downstream process, whose output changes exactly two URLs, and
so on. No content hashing is required anywhere — URL equality is the signal.

## The reuse rule

A fragment's inputs determine its output: the **set of input part URLs it
consumes** (across all dataset parameters), the process's non-fragment
parameters, and the process code (type + environment image digest). These form
its **content key** — in practice the **canonical hash of the per-fragment
process-spec document**, which already contains exactly these determinants (see
[`fragment-store.md`](./fragment-store.md)), so there is no separate tuple to
assemble. A fragment is not owned by a version — it is an entry in a content-addressed
**fragment store**, so a re-run **resolves each fragment's key against that
store** rather than diffing against the immediately previous version.

For fragment `F` of the version being realised, the coordinator computes `F`'s key
and resolves it:

> - store entry **DONE** → **link** `F` to that result (reference its output URLs;
>   run nothing);
> - store entry **RUNNING** → **attach** to the in-flight computation (run
>   nothing, share its result);
> - **FAILED or absent** → **run** `F`.

- Any change to a non-fragment parameter (scalars, config, a whole-dataset
  parameter with no parts) — or to the process code — changes **every** fragment's
  key, so all re-run. This is deliberately coarse: there are no per-fragment
  parameter overrides.
- Otherwise `F`'s key changes iff some dataset parameter's part named `F` changed
  URL (an absent/empty part contributes no URL, so present-vs-absent is a change).
  An unchanged key with a DONE entry links; an unchanged key still being computed
  attaches; a changed key with no prior successful entry runs.

Resolving against the store rather than strictly against N−1 is what lets a re-run
started **while a previous re-run is still in flight** attach to the fragments that
previous run is already computing, instead of recomputing them — the
concurrent-edit case (worked example below; see also
[`fragment-store.md`](./fragment-store.md)).

### Preconditions and edge cases

- **Nothing in the store yet** (first run, or first run after migration): every
  key is absent, so every fragment runs.
- **Linkability:** a key can be linked only if its store entry is `DONE`; a
  `RUNNING` entry is attached to; a `FAILED` or absent key runs. A failed entry is
  **retryable** — re-running resolves to the same key and relaunches it in place
  (see [`fragment-store.md`](./fragment-store.md), "Retry"), it is not a tombstone.
- **New / removed parts:** a part present now but with no prior successful entry
  has nothing to link → runs. A part no longer produced is simply absent from the
  new version's manifest.
- **Reuse is always safe to skip:** if identical content ever ends up under
  different URLs (something recomputed without linking), the fragment merely
  re-runs unnecessarily. That is missed reuse, never a wrong result — linking is
  an optimization, recomputation is always correct. (This is also why migration
  can be forward-only: historical results outside the store simply re-run once.)

## Consequences

1. **No on-disk format change.** The existing `parts` structure already carries
   everything: arbitrary part keys and per-part file URLs. Reuse needs no
   per-part hash and no new fields in the dataset.

2. **Change detection is metadata-only.** The backend derives each fragment's key
   from the `parts` URL maps of the current inputs and matches it against the
   store. It never reads part bytes, keeping it a lightweight coordinator.

3. **Each fragment's content key indexes the store.** The key (code +
   non-fragment parameters + consumed input part-URL set) is what a re-run looks
   up to decide link / attach / launch — no per-part content hash of the *output*
   is needed, and no N−1 bookkeeping; the key is computed from the current inputs
   and matched against the store (see [`fragment-store.md`](./fragment-store.md)).

4. **No retention problem.** Linking means later versions reference earlier
   versions' byte locations by URL — but this system has **no per-version,
   per-dataset or per-process deletion**; the only delete is of a whole project,
   which removes all of its storage together. Links only ever exist within a
   single project, so a linked reference can never dangle, and no link-aware
   garbage collection is needed.

## Worked example

A processing step over a 200-flightline survey, with a manual-edit parameter:

- **v1:** no edits. The edit parameter is empty (no parts). All 200 fragments
  run. Each version fragment records the survey part URLs it consumed.
- **v2:** the user edits flightlines `L050` and `L137`. The frontend edit flow
  (the dataset-construction endpoint) produces a new edit dataset that links the
  198 unchanged edit-parts to their v1 URLs and
  writes new URLs only for `L050` and `L137` (in fact, in v1 those parts were
  empty, so present-vs-absent already differs).
- Change detection: non-fragment parameters unchanged; the survey parameter's
  part URLs unchanged; the edit parameter's part URLs differ only for `L050` and
  `L137`. So exactly those two keys are absent from the store and run; the other
  198 keys are `DONE` and link to v1's outputs, byte-for-byte, with no copy and no
  compute.
- **v3, concurrent:** while v2's `L050`/`L137` fragments are still running, the
  user edits `L200` and re-runs. v3's `L200` key is new → runs. v3's `L050` and
  `L137` keys are **unchanged from v2** (the v3 edit dataset carries v2's edits
  forward) and their store entries are still `RUNNING` → v3 **attaches** to them
  rather than recomputing. The remaining 197 link to `DONE` entries. So v3 launches
  one new fragment (`L200`) and shares v2's two in-flight ones — the edit of
  `L200` proceeds without waiting for, duplicating, or clobbering the `L050`/`L137`
  work. (This relies on the frontend edit flow chaining each edit dataset off the
  previous one — the link-forward rule of "URL identity is content identity"
  above — so edits accumulate rather than one edit dropping another's.)
