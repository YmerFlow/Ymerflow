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
Add `parallelism` (positive integer, default **1**) alongside `cpu`/`memory`/
`ephemeral-storage` in `resource_requests`. Validated like the others
(`Process.create_queued`): a positive integer; `P=1` is the always-valid default
reproducing 03's single-pod behaviour. **Pod size is independent of `P`** — a batch
pod runs fragments sequentially, so peak footprint is one fragment, sized exactly
like a single-fragment pod; the existing single-node-capacity check at submit
(`create_queued`, `process.py:279-287`) is **unchanged** (it validates `cpu`/
`memory` against one node, not `P`).

### Batching the runnable fragments
In the coordinator (`run_task`, post-fan-out): take the set of fragments that must
run (in 03, all of them; with 05, the non-linked ones) and distribute them over
`min(P, n_runnable)` batches, each batch a pod handed its **ordered list** of
per-fragment parameter sets (the `FRAGMENTS_JSON` protocol from 03). Create **every
batch's Job at once**, all suspended; **Kueue** admits as many as cluster quota
allows and suspends the rest — exactly today's across-version parallelism, now
across a version's batches. `P` bounds how many pods exist; Kueue bounds how many run
at once. `P` auto-scales down a cheap run (05): if only 2 fragments are runnable,
there are at most 2 batches regardless of `P`.

- **Batch identity** `(process_version_id, batch_index)`; Job name
  `process-{id}-v{version}-b{batch_index}`. Batch membership is recomputed fresh each
  version — an execution grouping, not stable identity (nothing downstream references
  a batch).
- **Assignment policy:** round-robin / contiguous chunking of runnable fragments into
  `min(P, n)` batches (confirm — see decisions).

### Deadline scaling
`active_deadline_seconds` is a **per-pod** budget, so it must be scaled to the batch:
**per-fragment `deadline_seconds` × number of fragments in the batch**. Additionally
the **runner enforces the per-fragment budget inside its loop** so one runaway
fragment can't consume the whole pod's deadline and starve its batch-mates.

### Monitoring, state, billing across batches
- `monitor_job` already operates per batch (01). The coordinator starts one monitor
  per batch. `ProcessVersion.recompute_state` (01) already rolls up fragments across
  batches: any non-terminal batch → version in progress; all fragments DONE → DONE;
  any FAILED → FAILED. A **whole-pod failure** (OOM/deadline/eviction) leaves every
  not-yet-run fragment in that batch partial-less → FAILED; already-completed
  fragments keep their partials → DONE (version-fragments.md "State derivation").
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

1. **Fragment→batch assignment:** contiguous chunks vs. round-robin. Recommend
   contiguous (simpler, keeps nearby flightlines together). Either is correct —
   batching never changes which fragments run.
2. **Deadline model:** per-fragment `deadline_seconds` × batch size for the pod, plus
   an in-loop per-fragment kill. Confirm the per-fragment budget is the existing
   `deadline_seconds` (yes) and how the runner enforces it (watchdog thread /
   `signal.alarm` / subprocess timeout).
3. **`parallelism` UI:** a slider/field in the process editor resource panel bounded
   like the others. Confirm whether to surface it now or only accept it via MCP/API
   first.
4. **Job-name length:** `process-{uuid}-v{n}-b{k}` must stay within the k8s 63-char
   name limit; confirm truncation/hashing is unnecessary given current id formats (or
   add it).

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
4. **Deadline scaling:** set a per-fragment deadline so a fat batch would exceed a
   single-fragment budget; confirm the pod's `active_deadline_seconds` is scaled and
   the run isn't killed prematurely; confirm a deliberately-hung single fragment is
   killed by the in-loop per-fragment budget while its batch-mates still complete.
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
