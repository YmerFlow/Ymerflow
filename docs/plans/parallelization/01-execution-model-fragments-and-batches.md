# 01 — Execution model: version fragments and batches

## Status

Plan. Implements the foundation of the
[version-fragment execution model](./architecture/version-fragments.md). **Not yet
implemented.** This is a **behaviour-preserving refactor** — after it lands, every
process runs exactly as today, with the new data model underneath.

## Goal

Introduce the two execution units the rest of the parallelization work hangs off —
the **`VersionFragment`** (unit of identity/reuse) and the **`Batch`** (unit of
execution = one Kubernetes Job/pod) — while every version remains **one root
fragment in one batch = one Job**. No fan-out, no reuse, no rootless output yet.
External behaviour is **byte-identical** to today; this plan only re-plumbs where
the Job name, billing clock, and derived state live.

This de-risks the invasive part of the architecture (rewiring `monitor_job`,
billing, cancel, state) in isolation, before any new semantics are added in 03+.

## Today (confirmed in code)

- `Process → ProcessVersion`, one k8s Job per version named
  `process-{process_id}-v{version}` (`job_orchestrator.create_job_manifest:57`).
- The per-run execution fields live on `ProcessVersion`: `k8s_job_name`,
  `k8s_namespace`, `k8s_cluster_id`, `started_at`/`completed_at`,
  `resource_requests`, `deadline_seconds`, `refresh_token_hash`,
  `last_monitored_at`, the `log_*` fields, and `state`
  (`backend/models/process.py:325-371`).
- `run_task` builds and submits the one Job (`process.py:1077-1293`); `monitor_job`
  watches it and terminalizes via `_handle_job_completion`, which runs the billing
  hook, `_create_outputs`, and sets `state` (`process.py:998-1075`).
- Billing fires once per version: `job_pre_run` in `run_task` (`:1132`),
  `job_completed` in `_handle_job_completion` (`:1040`).
- Cancel deletes the single Job (`backend/routers/processes.py`, the
  `.../cancel` endpoint).

## Target model

```
Process
 └─ ProcessVersion     params, type, environment, resource_requests, deadline; state DERIVED
     └─ VersionFragment part_path=root   (exactly one)
         └─ Batch 0 → one Job/pod        (exactly one; owns k8s_job_name, billing clock)
```

Two new tables; the execution/billing columns **move off `ProcessVersion` onto
`Batch`**; `ProcessVersion.state` becomes a **derived roll-up** of its fragments.

### `VersionFragment`

In this plan a fragment is addressed by `(process_id, version, part_path)` with
`part_path` always the sentinel `root`. Its **stored content-key identity** — the key
that makes a fragment an entry in a content-addressed store shared across versions —
arrives in [05](./05-fragment-reuse.md) (see
[fragment-store.md](./architecture/fragment-store.md) and
[version-fragments.md "Identity"](./architecture/version-fragments.md)); here there is
no store and no reuse, so a fragment is just a per-version row. Columns:

- `id` PK, `process_version_id` FK, `part_path` (String), `state`
  (`ProcessState`-valued: QUEUED/STARTING/RUNNING/DONE/FAILED), `batch_id` FK
  nullable (a linked/attached fragment — 05 — has none; here always set).
- Content-key / store-location columns (`content_key`, output location,
  `consumed_input_urls`, …) are **not** added here — they land in
  [05](./05-fragment-reuse.md). This plan adds only addressing + state + batch link.

### `Batch`

Identity `(process_version_id, batch_index)`; owns one Job. Columns moved from
`ProcessVersion`: `k8s_job_name`, `k8s_namespace`, `k8s_cluster_id`, `started_at`,
`completed_at`, `refresh_token_hash`, `last_monitored_at`, and the `log_*` fields
(log retrieval is per-pod). `resource_requests`/`deadline_seconds` **stay on
`ProcessVersion`** (they describe the requested run; a batch's effective pod
deadline is derived — see 04). In this plan there is exactly one batch,
`batch_index = 0`.

### Derived version state (pragmatic: derive-and-persist)

The architecture says `ProcessVersion.state` is derived from its fragments. Many
queries, the WS refetch, and an index read/write `ProcessVersion.state`
(`process.py:337`). Rather than make it a pure Python property (which would break
the index and every `state.in_(...)` filter), **keep the `state` column and
recompute it from the fragments** on every fragment/batch transition:

- any fragment non-terminal → version QUEUED/STARTING/RUNNING (mirror the batch's
  phase);
- all fragments DONE → version DONE (after outputs);
- any fragment FAILED (and none still running) → version FAILED.

With one fragment this is identical to today. A single helper
`ProcessVersion.recompute_state(db)` is the only writer of `state`; `update_state`
is reworked to go through it.

## Changes

### DB models + migration
- `backend/models/process.py`: add `VersionFragment` and `Batch` classes; add
  relationships `ProcessVersion.fragments`, `ProcessVersion.batches`,
  `Batch.fragments`. Move the execution columns listed above onto `Batch`.
- New Alembic migration (generate the revision id with real entropy per CLAUDE.md
  rule 9): create the two tables; **backfill** one `Batch` + one root
  `VersionFragment` per existing `ProcessVersion`, copying `k8s_job_name`,
  `k8s_namespace`, `k8s_cluster_id`, `started_at`, `completed_at`,
  `refresh_token_hash`, `last_monitored_at`, `log_*` into the batch and setting the
  fragment `state` from the version `state`. Drop the moved columns from
  `process_versions` **after** backfill. Historical terminal versions get a DONE/
  FAILED fragment so reads are uniform. This is the first half of the **forward-only,
  metadata-only migration** in [fragment-store.md "Migration"](./architecture/fragment-store.md)
  (recast legacy versions as single root fragments in place — **no bytes moved**); 05
  completes it by adding the content-key/location columns and backfilling legacy
  fragments with **no key** and their output location left at the existing
  `processes/{id}/{version}/datasets/…` path.

### Orchestration
- `run_task` (`process.py:1077`): after the pre-run billing + resolution, create the
  single `Batch`, then submit its Job via `create_job(...)` exactly as today, storing
  `k8s_job_name`/`namespace` **on the batch**. Billing `job_pre_run` moves to
  per-batch (one batch now, so unchanged).
- `monitor_job`: re-key from `(process_id, version)` to a **batch** (or
  `(process_id, version, batch_index)`); read `k8s_job_name` and write
  `last_monitored_at`/`log_*` on the batch. `_wait_for_pod`,
  `_handle_job_completion`, `_resolve_ttl_404`, `_reap_job`,
  `resume_orphaned_monitors` all operate on a batch. `_handle_job_completion`
  derives the **fragment** state from the batch pod's terminal status (success →
  fragment DONE; failure → FAILED), runs `job_completed` billing per batch, then
  calls `recompute_state` to roll the version up. `_create_outputs` is unchanged
  (one dataset scan per version, as today — the per-fragment marker/merge model is
  [03](./03-fanout-and-rootless-output.md)).
- Cancel endpoint (`routers/processes.py`): delete the version's batch Job(s). One
  batch now; the loop-over-all-batches generalization is [04](./04-parallelism-batching.md).
- `resume_orphaned_monitors` sweep + reap: iterate batches, not versions.

### Reads / serialization
- `ProcessVersion.to_dict` / `to_detail_dict` / `build_outputs`: unchanged output
  shape. Where they read `started_at`/`completed_at`/`run_length`, read from the
  (single) batch. `run_length` = batch span; for multi-batch (04) it becomes the
  span across batches — note the TODO but keep single-batch behaviour here.
- The credential-refresh `/internal/.../storage-credentials/refresh` endpoint
  (`routers/internal.py`) looks up `refresh_token_hash` — point it at the batch.

## Design decisions to confirm

1. **Derive-and-persist `state` vs pure property.** This plan recommends keeping the
   `state` column as a recomputed roll-up (preserves the index + all `state` filters
   + the WS refetch). Confirm over a pure Python property.
2. **Where `resource_requests`/`deadline_seconds` live.** Recommend keeping them on
   `ProcessVersion` (they describe the requested run); the per-pod deadline is
   derived per batch in 04. Confirm.
3. **Log fields on batch.** Log retrieval is per-pod, so `log_*` move to `Batch`.
   Confirm (alternative: keep a version-level log view aggregating batches — not
   needed until 04).
4. **Migration backfill of in-flight versions.** Recommend running the migration with
   the system quiesced (no running jobs); a non-terminal version at migration time
   gets a batch carrying its live `k8s_job_name` so the post-restart orphan sweep
   re-attaches. Confirm the operational procedure.

## Validation — behaviour-identical regression against live local deployment

Gate: **every existing process type runs exactly as before.** Drive the real local
deployment via the YmerFlow MCP server (CLAUDE.md rule 11), not ad-hoc scripts.

1. Before: note current behaviour of an **XYZ import**, a **processing** step, an
   **inversion**, `create_environment`, and `build_frontend_plugin`.
2. Apply the plan; run migration on a copy of the DB; confirm backfill created one
   batch + one root fragment per historical version and the app still lists them.
3. Re-run each process type: each reaches DONE with identical outputs
   (`_create_outputs` produces the same `Dataset` rows), logs stream, billing charges
   once, the version `state` transitions QUEUED→STARTING→RUNNING→DONE as today.
4. **Failure path:** an import with bad input reaches FAILED with the input error in
   logs (fragment FAILED → version FAILED), billed for the pod.
5. **Cancel:** cancel a queued/running version → its batch Job (and pod/Workload) are
   deleted; version FAILED.
6. **Restart resilience:** kill the backend mid-run; `resume_orphaned_monitors`
   re-attaches to the batch and the version terminalizes correctly; TTL-404 recovery
   still works via the version completion marker.

Pass = zero observable difference from today in outputs, logs, billing, state,
cancel, and restart-recovery; fail = any divergence.

## Affected files

- `backend/models/process.py` — new `VersionFragment`/`Batch`; move exec columns;
  `recompute_state`; rework `run_task`, `monitor_job`, `_wait_for_pod`,
  `_handle_job_completion`, `_resolve_ttl_404`, `_reap_job`,
  `resume_orphaned_monitors`, `update_state`, `to_dict`.
- `backend/alembic/versions/<new>.py` — tables + backfill + column drop.
- `backend/routers/processes.py` — cancel operates on the version's batch(es).
- `backend/routers/internal.py` — refresh-token lookup on the batch.
- `backend/services/job_orchestrator.py` — Job name may incorporate `batch_index`
  (`process-{id}-v{version}-b{batch}`); with one batch keep `-b0` or omit — confirm.

## Not doing (deferred to later plans)

- No fan-out, no multiple fragments, no rootless output, no per-fragment `index.json`
  marker merge (→ [03](./03-fanout-and-rootless-output.md)).
- No `parallelism`/multi-batch (→ [04](./04-parallelism-batching.md)).
- No content-addressed store — no content key, no link/attach/launch resolution, no
  retryable-in-place failure, no `fragments/{hash}/` layout (→
  [05](./05-fragment-reuse.md)).
- Not fixing the pre-existing cancel-leaves-Kueue-Workload orphan defect (explicitly
  out of scope per version-fragments.md).
