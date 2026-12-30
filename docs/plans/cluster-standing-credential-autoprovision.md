# Standing backend credential (Mode C): autoprovisioning clusters

## Overview

Modes A (`cluster-dormancy-delete-recreate.md`) and B (`cluster-ui-cloud-login.md`) both
hold to one deliberate invariant: **the backend holds no standing cluster-lifecycle
credential.** Mode A hands the admin a one-liner to run locally; Mode B uses a session-only
delegated token that is discarded on logout. Both therefore require a human in the loop for
every enable/disable — Mode A a human running a script, Mode B the *admin's* live browser
session.

Mode C deletes that invariant on purpose, because the feature it exists to serve cannot be
built without it: **autoprovisioning**. A cluster set to `autoprovision` is:

- **disabled automatically** whenever it has sat idle (no queued/running jobs) for longer
  than a per-cluster timeout `X`, dropping billing to $0 (reusing Mode A's `deprovision()`);
- **enabled automatically** whenever a user submits a job to it, with the job accepted and
  then dispatched once the cluster comes up.

Autoprovision fires on an *arbitrary user's* job submission — possibly not the admin,
possibly at 3am, with no session and no human watching. Unattended, backend-driven cluster
lifecycle **requires a standing backend credential**. That is the whole reason Mode C
exists; it is not merely "Mode B but persistent."

Mode C is **additive** and coexists with A and B on the same primitives. Manual enable/disable
(A's one-liner, B's one-click) remain available; `autoprovision` is an opt-in per-cluster
behaviour layered on top for `supports_dormancy` providers.

## Prerequisite

Depends on `cluster-dormancy-delete-recreate.md` (Mode A), which defines the
`supports_dormancy` flag, the `deprovision()` provider primitive, the
`dormant`/`deprovisioning`/`provisioning` status values, the job-only/app-hosting safety
guard, and the cancel-in-flight-jobs step. Mode C reuses all of them unchanged. It relates to
Mode B (`cluster-ui-cloud-login.md`) — both execute lifecycle primitives in-backend and both
need `bootstrap()`/`deprovision()` to accept an injected credential — but differs in *credential
lifetime*: B's token is session-only; C's is a standing, stored, dedicated credential.

## What already exists (confirmed by reading the code)

- **Submit is synchronous and makes a live call to the target cluster.**
  `Process.create_queued` (`backend/models/process.py:391-545`) resolves the cluster via
  `get_allowed_clusters()` (`:475`) and then calls
  `provider.node_capacity(k8s_clients.get(cluster), cluster.provider_config)` (`:495`) — a
  real k8s API call to the cluster — to validate CPU/memory/deadline *at submit time*
  (`:488-504`). A dormant cluster has no endpoint, so **this validation cannot run against a
  cold cluster**; it must be deferred (Design decision 4).
- **There is no dispatcher loop.** Dispatch is fire-and-forget: `create_queued` commits a
  `QUEUED` version and then does `asyncio.create_task(version_obj.run_task(username))`
  (`:543`). `run_task` (`:1559+`) builds and submits the K8s Job via
  `backend/services/job_orchestrator.py` (`create_job` `:298-342`). Nothing scans for `QUEUED`
  versions to dispatch — so autoprovision's "accept now, dispatch when warm" needs the
  backend to *withhold* the `run_task` kick for a cold cluster and fire it on enable-completion.
- **`QUEUED` already means "created, not yet dispatched"** — `ProcessState` is
  `QUEUED/STARTING/RUNNING/DONE/FAILED` (`:241-246`), state is derived by rollup from
  `VersionFragment.state` (single writer `update_state` `:777-802`). The holding state we need
  already exists; we simply don't auto-fire `run_task` for a cold cluster.
- **There is exactly one periodic loop**, `_orphan_sweep_loop` (`backend/main.py:54-90`,
  default 300s). It is the natural home for the idle-reaper — no new scheduler required.
- **Cloud credentials are plugin territory.** Core has no cloud-creds path;
  `bootstrap()`/`teardown()` are passthrough/no-op in core (`kubeconfig.py`,
  `same_as_backend.py`) and real provisioning lives in the GCP/Azure plugins. Mode C's standing
  credential therefore belongs in the plugins, not the backend core.
- **`get_allowed_clusters` filters `active == True`** (`backend/models/cluster.py:55-69`), so a
  dormant cluster is excluded from the allowed set and from the submit picker. An autoprovision
  cluster must remain *selectable-but-cold*.

## Design decisions

### 1. Standing credential: a dedicated, scoped service account / service principal

The backend stores a **dedicated** GCP service account / Azure service principal with
**least-privilege cluster-lifecycle roles scoped to a single project (GCP) or resource group
(Azure)** — not subscription-wide, and **not** a captured human refresh token. Rationale: the
credential is not tied to a person (survives staff changes), is independently revocable, and
its blast radius is bounded to one project/RG even if the backend is compromised.

The in-UI cloud login (reusing Mode B's OAuth flow) is used to **authorize provisioning that
SA/SP**, not to capture the admin's own token for standing use. The resulting credential
(GCP SA key JSON / Azure SP secret) is stored **encrypted at rest** and **never** written to
`provider_config` plaintext, the clusters table in the clear, or logs (CLAUDE.md rule 8 — surface
errors, never log secrets). Storage mechanism is an open question (encrypted DB column vs k8s
Secret vs external secret manager — Open question 1).

The credential is injected into `bootstrap()`/`deprovision()` exactly as Mode B specifies
(the optional `credentials=` parameter, falling back to ADC when `None`). Mode C supplies the
stored credential; Mode B supplies the session token; Mode A/deploy-time supply ADC. One recipe,
three credential sources.

### 2. Autoprovision toggle and the idle-reaper

A per-cluster `autoprovision` opt-in (new boolean on `Cluster`; `provisioning_status` already
free-text so the status values from Mode A suffice) with a per-cluster idle timeout `X`.

The reaper extends `_orphan_sweep_loop` (`backend/main.py`): for each `autoprovision` cluster
currently `active`, if it has **no** `QUEUED/STARTING/RUNNING` versions (`k8s_cluster_id ==
cluster.id`) and its last activity is older than `X`, run the Mode A disable path
(`deprovision()` with the stored credential) under the status guard (Design decision 5).
Last-activity signal: a `last_used_at` column on `Cluster` stamped at submit and at job
completion (cheap, explicit) rather than scanning timestamps across all versions (Open
question 3 covers the default `X` and a minimum-uptime cooldown to prevent thrash).

### 3. Autoprovision enable-on-submit; wake-spend gated by existing visibility

On submit to a cold (`dormant`) autoprovision cluster:

1. **Authorization = existing cluster-visibility gating.** No new gate: if a user may target
   the cluster (it is in their `get_allowed_clusters` set via the `select_clusters` hook), their
   submit may wake it. Waking spends cloud money, and that spend is bounded by the same
   per-project/user visibility that already governs who can run on the cluster.
2. Atomically transition `active→provisioning` with a **compare-and-set** on
   `provisioning_status` (DB row lock), so N concurrent submits trigger **exactly one**
   `bootstrap()`. All N versions are accepted as `QUEUED` and *withheld* (no `run_task` kick).
3. Run `bootstrap()` in the background (`run_in_executor`, per Mode B / CLAUDE.md rule 7) with
   the stored credential; flip to `provisioning` immediately.
4. On success: persist the enriched `provider_config`, set `active`/status terminal, then
   **dispatch every withheld `QUEUED` version** for that cluster (fire their `run_task`). On
   failure: set `failed` + stored error (never swallowed — rule 8); the withheld versions fail
   with a clear "cluster could not be provisioned" message.

Because `get_allowed_clusters` filters `active == True`, autoprovision clusters must be
included in the picker feed flagged *selectable-but-cold* (distinct from Mode A's dormant
non-selectable state) so a submit can reach them and wake them.

### 4. Cold submit: accept and defer capacity validation

The live `node_capacity()` check at submit (`process.py:495`) cannot run against a cold
cluster. For a cold autoprovision cluster, submit **accepts the job into `QUEUED` and skips the
live check**, validating instead against **cached node-sizing** persisted in `provider_config`
at the previous provision (single-node CPU/mem and `max_runtime_seconds` are known from the
create inputs), and/or **re-validating at dispatch time** once the cluster is warm. A request
that cannot ever fit the cluster's node sizing is still rejected at submit against the cached
value — only the *live* node-listing is deferred. Exact split (cache vs dispatch-time
re-validate) is Open question 2.

### 5. Races and idempotency

- **Double-enable:** the CAS `active→provisioning` guard (Design decision 3) ensures one
  `bootstrap()`; `bootstrap()` is idempotent (Mode A) as a backstop.
- **Submit arrives mid-disable:** the reaper transitions `active→deprovisioning` under the same
  per-cluster status guard and **bails if any non-terminal version exists**. A submit that finds
  the cluster `deprovisioning` waits for `dormant` then re-enables (rather than dispatching onto
  a cluster being torn down).
- **Thrash:** a minimum-uptime / cooldown so a job arriving just after a disable does not
  repeatedly eat the multi-minute recreate (Open question 3).
- **Backend restart mid-flight:** a version committed `QUEUED` but withheld (cluster still
  cold) has a batch with no `k8s_job_name`, which today's `respect_heartbeat` sweep deliberately
  skips (`process.py:1085-1088`). The dispatcher logic added here (dispatch-on-enable, plus a
  recovery pass that re-dispatches withheld `QUEUED` versions on an `active` autoprovision
  cluster) must cover this seam.

## Phases

1. **Credential injection** — (shared with Mode B) add the optional `credentials=` parameter to
   GKE/AKS `bootstrap()`/`deprovision()`, ADC fallback when `None`.
2. **Standing credential provisioning + storage** — in-UI flow to provision the dedicated scoped
   SA/SP via the admin's cloud login; encrypted-at-rest storage; injection into the primitives.
   Never persisted to `provider_config`/logs.
3. **Autoprovision model** — `autoprovision` flag + per-cluster idle timeout `X` + `last_used_at`
   on `Cluster` (real-entropy migration id — CLAUDE.md rule 9). Keep autoprovision clusters in
   the picker feed as selectable-but-cold.
4. **Idle-reaper** — extend `_orphan_sweep_loop` to disable idle autoprovision clusters via
   `deprovision()` under the status guard, with cooldown.
5. **Enable-on-submit + dispatcher** — CAS enable, withhold `run_task` for cold clusters, run
   `bootstrap()` as a background task with the stored credential, dispatch withheld `QUEUED`
   versions on completion; recovery pass for backend restarts.
6. **Deferred capacity validation** — cache node-sizing in `provider_config` at provision;
   validate cold submits against the cache and/or re-validate at dispatch.
7. **Admin UI** — the `autoprovision` toggle + idle-timeout field per cluster; surface the
   standing-credential connection state; cold/warming status in the list (reuse Mode A badges).
8. **Docs** — document the standing-credential model (dedicated scoped SA/SP, encrypted,
   revocable), the autoprovision lifecycle, and that wake-spend is gated by existing visibility.

## Open questions for the user

1. **Credential storage mechanism** — encrypted DB column vs k8s Secret vs external secret
   manager for the SA/SP key. (Leaning: whatever the deployment already uses for storage/registry
   secrets, for consistency.)
2. **Deferred-capacity split** — validate cold submits purely against cached node-sizing in
   `provider_config`, or also re-run the live `node_capacity()` check at dispatch once warm?
3. **Default idle timeout `X` and cooldown/min-uptime** — sensible defaults to avoid
   create/delete thrash given GKE create is multi-minute.
4. **SA/SP provisioning UX** — does the in-UI login *create* the dedicated SA/SP automatically
   (needs broad rights during that one login), or does the admin create it out-of-band and the UI
   just captures its key? The former is smoother; the latter keeps the broad right off the login.
