# Version fragments (execution model)

Part of the survey-parallelization architecture. This document specifies **how a
fragmentable process executes**: the `VersionFragment` unit, how a version fans
out over parts, how fragments are **batched into pods** and run, how they are
reused, and how their outputs assemble back into a single on-disk dataset. It is
referenced by the parallelization plan; it is not itself a plan.

Fragment **identity, resolution (link / attach / launch), the retryable-failure
lifecycle and the on-disk layout** are specified in
[`fragment-store.md`](./fragment-store.md), which this document builds on: a
fragment is an entry in a content-addressed store and a `ProcessVersion` is a
**manifest** of fragment keys. Reuse / change detection (which fragments run vs
link vs attach) is specified in [`reuse.md`](./reuse.md). This document covers the
execution representation — batching and the pod lifecycle; the store supplies
identity, and reuse supplies the per-fragment decision.

## The model

Today: `Process → ProcessVersion`, with exactly one Kubernetes Job per
`ProcessVersion`; `state`, the k8s/monitor/log fields, and output discovery all
hang off the version (see `backend/models/process.py`,
`backend/services/job_orchestrator.py`).

New: two levels below the version — the **version fragment** (the unit of reuse,
identified by its content key as a store entry; see
[`fragment-store.md`](./fragment-store.md)) and the **batch** (the unit of
execution: one Kubernetes Job / pod, running a group of fragments one after
another).

```
Process
 └─ ProcessVersion                params, type, environment, parallelism; state DERIVED
     ├─ VersionFragment parts/L001 ┐
     ├─ VersionFragment parts/L002 ├─ batch 0 → one Job/pod  (runs its fragments in sequence)
     ├─ VersionFragment parts/L003 ┘
     ├─ VersionFragment parts/L050 ┐
     ├─ VersionFragment parts/L051 ├─ batch 1 → one Job/pod
     ├─ VersionFragment parts/L052 ┘
     └─ VersionFragment parts/L137 → linked (DONE in the store; in no batch, no Job)
```

A **`VersionFragment`** is the unit of reuse: one per part, identified by its
content key — a store entry recording the input it consumed (its memoization key;
see [`reuse.md`](./reuse.md) and [`fragment-store.md`](./fragment-store.md)) —
carrying a derived state. A **batch** is the unit of execution: the
coordinator groups the fragments that must run into batches and launches **one
Kubernetes Job (one pod) per batch**; that pod processes its fragments
**sequentially**, calling the process's `run()` once per fragment.

The per-run execution fields — `k8s_job_name`, `started_at`/`completed_at`,
resource requests, deadline, log-tracking, and the billing clock — live on the
**batch** (one pod = one Job = one billable run), not on the individual fragment.
`ProcessVersion` keeps the parameters, type, environment, and the parallelism
knob; its state is **derived** from its fragments (below). A fragment carries
only its part identity, its memo key, and its derived state (DONE / FAILED /
linked).

**Full unification, no fast path.** Every version has one or more fragments
grouped into one or more batches. A non-fragmented process is simply a version
with a single fragment (whose `part_path` is the root) in a single batch — one
pod, one `run()` call, exactly today's behaviour. There is no separate
non-fragmented code path.

Whether a given process runs whole-dataset (one root fragment) or per-part (one
fragment per part) is a **two-part choice**, kept distinct from execution
concurrency: (1) the **fan-out mode** — a process *type* declares its capability as
**whole-only / parts-only / either**, and when `either` the per-run choice is an
ordinary **process parameter** (in the spec doc, hence in the content key); (2) the
**`parallelism`** knob — how many pods the runnable fragments spread across — which is
a resource request, not a process parameter. The mode decides how many fragments
exist; `parallelism` only decides how many pods run them.

## Identity

A version fragment's **stored identity is its content key** — the **canonical hash
of its per-fragment process-spec document** (the env + process-type + parameters
doc, whose dataset parameters reference files by content-addressed URL). That single
hash folds in the process code, the non-fragment parameters, and the fragment's
input-part URLs with no separate tuple to assemble — and the identity is the key,
**not** the version that requested it. See [`fragment-store.md`](./fragment-store.md)
for the key and the store it indexes; a `ProcessVersion` references its fragments by
key. Within a version, a fragment is *addressed* by `part_path` for fan-out.

`part_path` is the path of the part within the dataset layout — `root` for the
whole dataset, `parts/<flightline>` for a line part. **The root is not special**:
it is just another `part_path`, which is why the degenerate (non-fragmented) case
needs no sentinel and no special handling — it is the fragment at `part_path =
root`.

A **batch** owns a single Kubernetes Job and is identified by the UUID the
coordinator mints for it. That UUID is used **verbatim as the Job name** and as the
per-attempt `{batch_id}` dir in the store layout (see
[`fragment-store.md`](./fragment-store.md)), so k8s, storage and the DB all key the
batch by one id. Identity therefore lives in k8s **metadata, not the name**:
selectable **labels** (`project_id`, `process_id`, `version`, `batch_index`) drive
the orphan-sweep selector and `kubectl -l …`, while human-readable **annotations**
(`project_name`, `process_name`) are never selected on (so their charset/length is
unconstrained). This replaces today's `process-{id}-v{version}` name scheme — anything
that parsed the old name reads a label or the DB instead. A launched fragment belongs
to one batch; a linked or attached fragment belongs to none. Batch membership is
recomputed fresh each time a version is realised — it is an execution grouping, not
stable identity, so nothing downstream references a batch.

## Parallelism and batching

Fan-out granularity (how finely the survey is cut for reuse) is deliberately
**decoupled** from execution concurrency (how many pods run at once). The part
structure fixes the first — one fragment per part, always, so a one-line edit
re-runs exactly one fragment. The user controls the second with a
**`parallelism`** value supplied in the process's `resource_requests`, alongside
the per-pod `cpu` / `memory` / `ephemeral-storage` that size a single pod:

- **`parallelism = P`** is the maximum number of pods to spread the run across.
  The coordinator takes the set of fragments that must run (the non-linked
  fragments; see [`reuse.md`](./reuse.md)) and distributes them over
  `min(P, n_runnable)` batches, each batch one pod running its fragments in
  sequence.
- Pod **size** (`cpu`/`memory`) is per-pod and independent of `P`. Because a pod
  runs its fragments **sequentially**, peak memory is one fragment's footprint
  regardless of how many fragments the batch holds — so a batch pod is sized
  exactly like a single-fragment pod, and the existing single-node-capacity check
  at submit (`Process.create_queued`, which validates `cpu`/`memory` against one
  node) is unchanged.
- **`P` is a ceiling, not a guarantee of simultaneity.** All batch Jobs are
  created at once and **Kueue** admits as many as cluster quota allows, suspending
  the rest — exactly as today. `P` bounds how many pods exist; Kueue bounds how
  many run concurrently.
- `P` scales the run down automatically on a cheap re-run: if only two fragments
  are runnable, there are at most two batches regardless of `P`, so reuse still
  collapses the work to the edited parts.

Why the knob matters — the economics are cluster-shaped:

- On a **narrow** cluster (e.g. a single-node deployment) a large survey's first
  run should use a **small `P`**: a few fat pods each looping over many fragments,
  so pod cold-start / image-pull / credential-mint overhead is paid a handful of
  times, not once per flightline. With `P = 1` the whole survey runs in one
  sequential pod — close to today's single-Job behaviour, but now reuse-aware
  across re-runs.
- On a **wide** cluster, a large `P` (up to one pod per fragment) maximises
  wall-clock parallelism, which is the point for inversion (which must be cut up
  to be tractable at all).

`P` is a user choice because only the user knows the cluster they are running
against; the platform does not guess it. It is validated like the other resource
requests (a positive integer); `P = 1` is the always-valid default that reproduces
today's one-pod behaviour.

## Fan-out and input narrowing

When a version fans out, the coordinator builds each fragment's effective
parameters by **substituting every dataset-valued parameter with that part's
file URL(s)** — or empty if the input has no part by that name (see the union /
missing-is-empty rules in [`reuse.md`](./reuse.md)). Because the whole dataset is
the `root` part, the same substitution produces the correct parameters for the
degenerate single-fragment case with no extra logic.

The coordinator then packs the runnable fragments into batches and hands each pod
its batch as an **ordered list of per-fragment parameter sets** (each
`{ part_path, parameters }`). The runner loops over them, invoking the process's
`run()` once per entry through the existing "params carry dataset URLs → pod opens
them with fsspec" machinery (`ymerflow_runner`), unchanged — just once per
fragment instead of once per pod. The per-process `run()` contract is untouched:
it still processes a single part and is unaware it is one of several in a pod.

## Execution and concurrency

Each batch is one Kubernetes Job, created via `job_orchestrator` — the
Job/manifest/monitor/log code is reused, now keyed per **batch** instead of per
version. The coordinator creates every batch's Job at once; **Kueue** admits as
many as quota allows and suspends the rest. This is precisely today's
across-version parallelism, now operating across the batches of a single version,
with the batch count capped by `P`.

Within a pod, the runner processes its fragments in sequence: for each, it calls
`run()`, and the fragment writes its own slice of the output (its part files into
`fragments/{hash}/{batch_id}/` + its `info.json` marker, below). A fragment whose
`run()` raises is logged (the traceback goes to the pod's logs — never swallowed)
and **skipped**, and the pod continues to the next fragment; a skipped fragment
simply writes no marker (see failure, below). Pod-level setup that is per-pod rather than per-fragment —
notably the short-lived-credential re-mint and the refresher subprocess
(`runner.py`) — runs **once per pod**, so a batch of K fragments spawns one
refresher, not K.

A fragment that is **linked** (resolved to a DONE store entry) is in no batch and
runs no Job; the coordinator records it directly as DONE. A fragment **attached**
to a still-RUNNING store entry (another in-flight batch of this or another version
is computing the same key; see [`fragment-store.md`](./fragment-store.md)) is
likewise in no batch of this version — it shares that batch's result.

**Cancellation.** A version now owns up to `P` Jobs rather than one, so
cancelling a version must cancel **every** batch it launched — deleting all of
those Jobs (and their pods / Kueue Workloads), not the single Job cancel handles
today. Linked fragments own no Job and need no teardown. (Fixing the
pre-existing defect where cancel leaves a Kueue Workload holding quota behind — a
manual `kubectl delete` is currently required — is **out of scope for this
plan**; the plan only requires that cancel address all `P` of a version's
batches, and does not undertake to fix that orphaning.)

The version's `deadline` is a **whole-run wall-clock budget** `T`, and the reserved
resource envelope is **(cpu + ram) × parallelism × `T`**. Because the batch pods run
in **parallel**, each pod's `active_deadline_seconds` is simply `T` (it loops its share
of fragments within that window) — *not* a per-fragment budget times the batch size.
The runner additionally enforces an in-loop per-fragment budget of the even share
`T / (fragments in the batch)` so one runaway fragment cannot consume the whole pod's
window and starve the rest.

## Output layout and assembly

**The layout has two levels: the fragment store and the per-version dataset
manifest.** A fragment's own bytes do **not** live under the version's dataset
dir — they live in the content-addressed store at
`fragments/{hash}/{batch_id}/…`, committed by a per-fragment `info.json` marker
(the full layout, the batch-id attempt dirs, and the written-last-and-atomically
commit discipline are specified in [`fragment-store.md`](./fragment-store.md)).
The version's output dataset at
`processes/{process_id}/{version}/datasets/{dataset_id}/` holds only the merged
**`info.json` manifest**, whose `files`/`parts` maps **link** to those store
URLs — so the on-disk *dataset* shape readers see is exactly today's
(`docs/architecture/storage.md`, `dataset_utils.py`), with the heavy bytes
referenced rather than copied beneath it. A **rootless** dataset is the case where
no root fragment contributed, so the top-level `files` key is absent — nothing
else differs.

Each fragment contributes only its own slice of the manifest. Per **output
dataset**, that slice is exactly:

- root fragment → `{ "files": { … } }`
- line fragment `L050` → `{ "parts": { "L050": { "files": { … } } } }`

plus the dataset-level scalars `{ id, mime_type, dataset_name }` the process wrote
— i.e. a one-part instance of the same `{ id, mime_type, dataset_name, files,
parts }` manifest schema. Because one fragment (one content key, one pod `run()`)
commonly produces **several** output datasets (e.g. an inversion emits the
processed data, a model, a synthetic, intermediate iterations), the fragment's
single commit marker **wraps these per-output slices in an `outputs` map keyed by
output name**:

```
fragments/{hash}/info.json  →  { "outputs": { "<dataset_name>": <one-part slice>, … } }
```

whose slice values carry the store URLs the fragment wrote under
`fragments/{hash}/{batch_id}/…` (or, for a linked/attached fragment, the store
URLs of the entry it resolved to). The marker is the fragment's **commit
marker** — written **by the winning pod itself**, last and atomically (a single
`PutObject`), its presence ⟺ DONE — which is what makes the `absent-marker ⟹
FAILED` derivation below sound; see [`fragment-store.md`](./fragment-store.md) for
why. The backend writes and promotes nothing; it only reads this marker.

Because every fragment writes into its own key-derived store dir
(`fragments/{hash}/{batch_id}/…`), fragments in the same pod and fragments in
different pods never collide, whatever the batching — so batching never affects
the on-disk result.

The version's canonical `info.json` is assembled, **per output name**, by a
**generic, process-agnostic merge** of that output's slices across the fragments'
markers: **take the first marker's slice as the metadata base** (its `mime_type`,
`dataset_name` — written by the process) and **union the `parts` (and `files`) maps
from all markers**. Part keys are distinct by construction (one fragment per part),
so the union never collides — a duplicate key across markers would signal a bug. The
merger knows nothing about datasets, parts, or process types; it copies opaque JSON.
The result is exactly today's `{ id, mime_type, dataset_name, files, parts }`. A
rootless dataset is just the case where no root fragment contributed, so the
top-level `files` key is absent.

Resolved details (flag in review if any is wrong):

- **Dataset metadata comes from the fragments; the id is a fresh per-version
  `uuid4`.** The process-produced scalars `mime_type` and `dataset_name` are taken
  from the first marker — the backend assigns nothing process-specific (no
  coordinator-supplied merge base, no on-disk skeleton file). The dataset **`id`**,
  however, is **not** taken from the marker: it is a fresh `uuid4` minted at assembly,
  because the id is only the `Dataset` row's primary key and its `/datasets/{id}/`
  path segment — **never a reuse key** (reuse keys on the per-part file URLs via
  fan-out narrowing, which are content-addressed and stable regardless of the id). A
  dataset is **not** a content-addressed shared object the way a fragment is; it is a
  **per-version manifest** (a thin index linking the shared fragment-store URLs), so it
  has a per-version identity. The real uniqueness key of an output within a version is
  `(process_version_id, dataset_name)` — `ProcessVersion.build_outputs` keys the
  version's outputs map on `dataset_name`, so it is unique per version by construction.
  Assembly (re-triggered on every batch terminalization and on recovery) is idempotent
  on that key: an output already recorded for this version by this name is left as-is
  (its fragment markers are write-once, so it already reflects the final content);
  otherwise it is created with a fresh id. (An earlier draft took the id from the first
  marker and needed a per-version `uuid5` fallback to dodge the resulting PK collision
  on linked re-runs; minting a fresh id outright is simpler and removes the collision.)
- **Marker location.** Each fragment's marker is an `info.json` at its key-derived
  store path `fragments/{hash}/info.json`, listing the URLs of the data files it
  wrote under `fragments/{hash}/{batch_id}/` (see
  [`fragment-store.md`](./fragment-store.md)). It shares the dataset manifest's
  name and schema — a fragment marker is a one-part slice of the same
  `{ files, parts }` manifest — and is distinguished by **path**, not name. The
  merger reads the markers of the version's referenced fragments and writes the
  merged result to the version's `datasets/{dataset_id}/info.json`.
- **Linked / attached fragments.** A linked or attached fragment runs no pod of
  its own in this version, so the coordinator takes its contribution directly from
  the store entry it resolved to — whose marker already points at that entry's
  store URLs (link, not copy; see [`reuse.md`](./reuse.md)). For an attached
  fragment the merge simply waits until that in-flight entry reaches DONE.
- **Who merges, when.** The backend performs the recursive merge after **every
  batch the version launched or attached to has reached a terminal state and every
  referenced fragment is DONE**. It is metadata-only (JSON, no part bytes), so it
  stays within the lightweight-coordinator rule. This replaces/extends today's
  `ProcessVersion._create_outputs` storage scan.

## State derivation and failure

A `VersionFragment`'s state is the outcome of **the specific attempt it bound to**
(the batch it LAUNCHed or ATTACHed to; or DONE if it LINKed a prior DONE entry),
**derived from that attempt's output artifact** once its batch's pod reaches a
terminal state, and then **frozen** — it is *not* a live view of the shared store
entry (see [`fragment-store.md`](./fragment-store.md), "Two state notions"). For the
bound attempt:

- its `info.json` marker is present → fragment **DONE**;
- its marker is absent → fragment **FAILED**.

Freezing is what keeps an *existing* version honest: a later version that re-runs the
same key and succeeds flips the **store entry** to DONE (for future reuse) but must
**not** touch an earlier version whose own attempt failed — that version stays FAILED,
owning its batch's failure logs.

DONE (and the output location) is thus the one durable fact recorded in storage;
whether a not-yet-done key is RUNNING or FAILED, and which batch is computing it,
is tracked in the backend DB (see [`fragment-store.md`](./fragment-store.md),
"Status"). This derivation is only sound because of the commit-marker invariant:
the marker is written last and atomically, so its presence guarantees its part
files are complete, and a mid-write crash can only leave it absent (→ FAILED,
correctly), never present-but-premature.

Deriving fragment state from the presence of its artifact — rather than from the
pod's exit code — is what lets a single pod carry many fragments: one fragment
failing does not condemn its batch-mates. The pod logs the error, skips that
fragment, and the others still write their markers and are DONE. This fits the
existing "backend scans storage for produced datasets" model (`_create_outputs`).
(A whole-pod failure — OOM, deadline, node eviction — leaves every not-yet-run
fragment in that batch without a marker, so they are all FAILED and retried on the
next re-run; the fragments the pod had already completed keep their markers and
are DONE.)

`ProcessVersion` state is then derived from its fragments:

- any fragment queued/starting/running (i.e. any non-terminal batch) → the version
  is in progress;
- all fragments `DONE` (including linked) → version `DONE`, after the info.json
  merge;
- any fragment `FAILED` → version `FAILED`.

Billing is **per batch/pod**: each batch is one billable run, its clock is the
pod's `started_at`/`completed_at` (set at the STARTING transition, as today), and
the `job_pre_run` / `job_completed` hooks fire once per batch. A version's cost is
the sum over its batches — and because linked fragments launch no pod, a cheap
re-run that re-batches only the edited parts is billed only for those pods.

**Failure recovery is a re-run that retries the failed key in place.** A failed
fragment's store entry is not `DONE`, so it is not linkable — but **FAILED is
retryable, not a tombstone** (see [`fragment-store.md`](./fragment-store.md),
"Retry"). Re-running the process resolves each fragment's key against the store
again: the previously-failed (and any genuinely-changed) keys resolve to
FAILED/absent and **run** — re-batched afresh over `min(P, n_runnable)` pods —
while everything else links to its DONE entry or attaches to one still in flight.
Because resource requests are not part of the key, "re-run with more memory"
retries the *same* key after an OOM. The earlier framing of this as "a new version,
not an in-place retry" is superseded: new-version and retry are the same store
operation, so there is still no separate single-fragment retry mechanism.

## Relationship to reuse

The decision of *which* fragments run, link or attach — the content key and its
resolution against the store — lives in [`fragment-store.md`](./fragment-store.md)
(identity and resolution) and [`reuse.md`](./reuse.md) (the change-detection
rule). This document provides the **batching** that packs the launchable fragments
into pods under the `parallelism` ceiling, and the machinery that runs and
assembles them. Batching is purely an execution concern: it never changes which
fragments run, only how many pods they are spread across.
