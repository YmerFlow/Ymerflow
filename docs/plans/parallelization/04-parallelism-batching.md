# 04 — Parallelism and batching

## Status

Plan. Implements the `parallelism` knob and multi-batch execution from
[version-fragments.md "Parallelism and batching"](./architecture/version-fragments.md).
**Not yet implemented.** Depends on [03](./03-fanout-and-rootless-output.md)
(fan-out exists; one batch). **Independent of [05](./05-fragment-reuse.md)** — can be
built before or after it.

## Goal

Decouple **execution concurrency** (how many pods) from **fan-out granularity** (one
fragment per part, fixed). Add a user-set **`parallelism = P`** that spreads the
runnable fragments across `min(P, n_runnable)` batches — each a pod looping its
fragments **sequentially** — so a large survey can run as one fat looping pod
(`P=1`, ≈ 03) or one pod per fragment (large `P`), without changing part structure or
output.

## Today after 03 (confirmed)

- A fragmentable version fans out to N fragments, **all in one `Batch` / one pod**
  that loops them sequentially.
- `resource_requests` (`{cpu, memory, ephemeral-storage}`) is passed verbatim into
  the pod's `V1ResourceRequirements` (`job_orchestrator:184-187`) and
  `deadline_seconds` → `active_deadline_seconds` (`:241`).
- Cancel (01) deletes the version's batch Job(s); with one batch it deletes one.
- Billing is per batch (01): `job_pre_run`/`job_completed` fire once per batch;
  `started_at`/`completed_at` live on the batch.

## Design

### `parallelism` in `resource_requests`
Add `parallelism` (positive integer, default **1**) — the **concurrency `P`**: how
many parts run at once — alongside `cpu`/`memory`/`ephemeral-storage` in
`resource_requests`, surfaced in the resource panel (decision 3). Validated like the
others (`Process.create_queued`): a positive integer; `P=1` is the always-valid
default reproducing 03's single-pod behaviour. `P` is a **separate knob** from the
**fan-out mode** (whole vs per-part), which is a process parameter gated by the type's
capability ([03 §1](./03-fanout-and-rootless-output.md)); `P` only bites in per-part
mode. **Pod size is independent of `P`** — a batch
pod runs fragments sequentially, so peak footprint is one fragment, sized exactly
like a single-fragment pod; the existing single-node-capacity check at submit
(`create_queued`, `process.py:279-287`) is **unchanged** (it validates `cpu`/
`memory` against one node, not `P`).

### Batching the runnable fragments
In the coordinator (`run_task`, post-fan-out): take the set of fragments that must
run (in 03, all of them; with 05, the non-linked ones) and distribute them over
`min(P, n_runnable)` batches, each batch a pod handed its **ordered list** of
per-fragment parameter sets (the `PARAMETERS_JSON`-carries-a-list protocol from 03).
Create **every
batch's Job at once**, all suspended; **Kueue** admits as many as cluster quota
allows and suspends the rest — exactly today's across-version parallelism, now
across a version's batches. `P` bounds how many pods exist; Kueue bounds how many run
at once. `P` auto-scales down a cheap run (05): if only 2 fragments are runnable,
there are at most 2 batches regardless of `P`.

- **Batch identity** a **UUID** (the batch's own id) — used verbatim as the **Job
  name** *and* as the `{batch_id}` dir in `fragments/{hash}/{batch_id}/`, so k8s,
  storage, and the DB all key the batch by one id. Identity lives in k8s metadata, not
  the name:
  - **labels** (selectable, id-safe): `project_id`, `process_id`, `version`,
    `batch_index` — drive `kubectl -l …` and the orphan-sweep selector;
  - **annotations** (arbitrary strings): `project_name`, `process_name` — human-readable
    for ops, never selected on, so their charset/length is unconstrained (unlike label
    values, which are ≤63 chars, `[A-Za-z0-9._-]`).

  `batch_index` is just an ordinal within the version for ordering/labels. Batch
  membership is recomputed fresh each version — an execution grouping, not stable
  identity (nothing downstream references a batch).
- **Assignment policy:** **round-robin** — deal the runnable fragments across the
  `min(P, n)` batches one at a time, so uneven per-fragment cost (e.g. long vs short
  lines) spreads evenly across pods rather than piling into one.

### Deadline (whole-run wall-clock budget)
The version's `deadline` is a **whole-run wall-clock budget** `T` (01 #2): the reserved
resource envelope is **(cpu + ram) × parallelism × T**. Because the batch pods run in
**parallel**, each pod gets `active_deadline_seconds = T` directly (it loops its share
of fragments within that window) — **not** a per-fragment budget × batch size. To stop
one runaway fragment from eating the whole window and starving its batch-mates, the
**runner enforces an in-loop per-fragment budget of the even share `T / (fragments in
the batch)`**.

### Monitoring, state, billing across batches
- `monitor_job` already operates per batch (01). The coordinator starts one monitor
  per batch. `ProcessVersion.recompute_state` (01) already rolls up fragments across
  batches: any non-terminal batch → version in progress; all fragments DONE → DONE;
  any FAILED → FAILED. A **whole-pod failure** (OOM/deadline/eviction) leaves every
  not-yet-run fragment in that batch marker-less → FAILED; already-completed
  fragments keep their markers → DONE (version-fragments.md "State derivation").
- **Billing** is per batch (01): a version's cost = sum over its batches; the
  `job_pre_run`/`job_completed` hooks fire once per batch. On a cheap re-run (05)
  that re-batches only edited parts, only those pods are billed.
- `run_length` / `started_at` / `completed_at` on the version become the span across
  its batches (finalize the 01 TODO).

### Cancellation across all batches
A version now owns up to `P` Jobs, so cancel must delete **every** batch's Job (and
pod/Kueue Workload), not one (version-fragments.md "Cancellation"). Linked fragments
(05) own no Job and need no teardown. (Fixing the pre-existing cancel-leaves-a-Kueue-
Workload orphan defect is **out of scope** — cancel must address all `P` batches but
does not undertake to fix that orphaning.)

## Design decisions to confirm

1. **Fragment→batch assignment — CONFIRMED: round-robin.** Deal runnable fragments
   across `min(P, n)` batches one at a time, so uneven per-fragment cost spreads evenly
   across pods. (Batching never changes *which* fragments run, only their grouping.)
2. **Deadline model — CONFIRMED (01 #2): whole-run wall-clock budget `T`.** Each pod
   gets `active_deadline_seconds = T` (pods parallel; each loops its share within `T`);
   reserved envelope = (cpu + ram) × parallelism × `T`. The runner enforces an in-loop
   per-fragment budget of `T / (fragments in batch)` so one runaway can't starve its
   batch-mates. Confirm only the **runner enforcement mechanism** (watchdog thread /
   `signal.alarm` / subprocess timeout).
3. **`parallelism` UI — CONFIRMED: surface in the resource panel now.** A small
   integer field/slider next to `cpu`/`memory`/`ephemeral-storage`, bounded/validated
   like them (positive integer, default 1). **Scope note — two distinct knobs, only one
   is here:** the resource panel carries **concurrency `P`** (how many parts run at
   once). Whether to run whole-dataset-as-one-fragment vs per-part (the **fan-out
   mode** boolean) is a **process parameter**, gated by the process type's three-way
   capability declaration (whole-only / parts-only / either) — see
   [03 §1](./03-fanout-and-rootless-output.md). `P` only bites in per-part mode;
   whole-dataset mode is one fragment regardless of `P`.
4. **Job name — CONFIRMED: the batch's UUID.** The Job name is just the batch's own
   UUID (= the `{batch_id}` storage dir), not an identity-encoding string — so 36 chars,
   no 63-char limit worry, no truncation/hashing/guard. Identity goes in k8s metadata:
   **labels** `project_id` / `process_id` / `version` / `batch_index` (id-safe,
   selectable) and **annotations** `project_name` / `process_name` (human-readable,
   arbitrary strings). Anything that parsed the old `process-…-v…-b…` name reads a label
   (or the DB) instead.

## Validation — against live local deployment

Prereq: 03 landed. Use a multi-flightline survey + the fragmentable processing step.

1. **`P=1` regression:** run with `parallelism=1` → one pod loops all fragments,
   output identical to 03. Confirms default is unchanged.
2. **Wide spread:** `parallelism = n_fragments` on a cluster with quota → up to one
   pod per fragment; all Jobs created suspended, Kueue admits up to quota and
   suspends the rest; version DONE when all fragments DONE; merged `info.json`
   identical to the `P=1` run (batching never affects on-disk result).
3. **Narrow cluster:** `parallelism` large but single small node → Kueue admits a few
   at a time; the run still completes correctly (P is a ceiling, not simultaneity).
4. **Deadline:** confirm each pod's `active_deadline_seconds` equals the version's
   whole-run budget `T` (not scaled by batch size), so a fat looping batch isn't killed
   prematurely; and confirm a deliberately-hung single fragment is killed by the in-loop
   per-fragment budget `T / (fragments in batch)` while its batch-mates still complete.
5. **Per-batch billing:** a run across K batches is billed K pod-runs; the version
   cost = sum over batches.
6. **Cancel-all:** submit with large `P` so several batches exist; cancel the version
   → **all** batch Jobs/pods deleted; version FAILED. (Note any residual Kueue
   Workload — the pre-existing defect — is expected and out of scope.)

Pass = `P` scales pod count without changing output; deadlines scale; billing and
cancel cover all batches; `P=1` ≡ 03.

## Affected files

- `backend/models/process.py` — `parallelism` validation in `create_queued`;
  batch-partitioning of runnable fragments in `run_task`; one monitor per batch;
  version span across batches; cancel iterating batches.
- `backend/routers/processes.py` — cancel deletes all of a version's batch Jobs;
  `resource_requests` schema accepts `parallelism`.
- `backend/services/job_orchestrator.py` — Job name per batch; batch-scaled
  `active_deadline_seconds`.
- `deps/Ymerflow-process-sdk/ymerflow_runner/runner.py` — in-loop per-fragment
  deadline enforcement.
- `frontend/src/jsoneditor/...` process editor resource panel (decision 3) — expose
  `parallelism`.

## Not doing

- No reuse (→ [05](./05-fragment-reuse.md)); batching here distributes **all**
  fragments (03's "all run") — with 05 it distributes the non-linked subset, no
  change to this plan's mechanics.
- Not fixing the cancel/Kueue-Workload orphan defect (out of scope per architecture).
