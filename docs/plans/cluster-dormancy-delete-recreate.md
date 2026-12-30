# Cluster dormancy: delete-to-$0 and single-click re-enable (Mode A)

## Overview

GKE and AKS job-only clusters cannot reach zero cost by being "stopped": GKE Standard has
no stop and its autoscaler/NAP can never drop the fixed system node pool below one node
(kube-dns, metrics-server, konnectivity, CSI live there), so an idle cluster still bills for
≥1 system VM plus the control-plane fee; AKS `stop` deallocates nodes but keeps managed
disks and a system-pool SKU reservation. The only path to a genuine $0 idle cost is to
**delete the cluster entirely** and **recreate it on demand**.

This plan adds a per-cluster **dormancy toggle** in the cluster admin UI:

- **Disable** — cancel any in-flight jobs on the cluster, delete the cloud cluster (and all
  cost-bearing resources), and mark the row `dormant`. Billing → $0.
- **Enable** — recreate the cluster, persist its freshly-enriched `provider_config`, and
  mark the row `active`.

The credential model is **Mode A**: exactly the UX used to create a GKE/AKS cluster today —
the admin downloads a one-liner and runs it locally against their own `gcloud`/`az`
session, which does the cloud work and reports back via a callback. **The backend holds no
cloud credentials.** (A second, in-UI-login credential model — "Mode B" — is a separate
plan, `cluster-ui-cloud-login.md`, that builds on the primitives defined here.)

Re-enable is **not instant**: GKE cluster create is a multi-minute operation. The admin runs
the one-liner; the cluster becomes selectable for jobs only once the callback reports it
`active`.

Scope is deliberately limited to **job-only clusters** (clusters that run process/analysis
Jobs and hold no persistent YmerFlow state). Deleting a cluster that also *hosts the
application* (backend/frontend pods, the Postgres PV, a reserved app static IP) would
destroy live state and is out of scope — see Design decision 4.

## What already exists (and what doesn't)

Confirmed by reading the code:

- `Cluster` (`backend/models/cluster.py`) is DB-backed with `active` (gates
  `get_allowed_clusters()` → job submission) and `provisioning_status`
  (`"active"`/`"pending"`/`"failed"`, plus the minikube registration flow). `provider_config`
  is opaque per-provider JSON.
- The existing **cluster-creation UX** for GKE/AKS is a downloadable templated script
  (`plugins/ymerflow-gcp/.../setup-gke.sh.in`, `plugins/ymerflow-azure/.../setup-aks.sh.in`)
  the admin runs locally against their `gcloud`/`az` session; it POSTs the result to a
  register-callback that fills in the Cluster row. Mode A dormancy mirrors this exactly.
- `ClusterProvider.bootstrap(provider_config) -> dict`
  (`backend/services/cluster_providers/__init__.py:159`) already **creates the cluster
  describe-before-create-idempotently** and returns an *enriched* config; GKE
  (`cluster_provider.py:811`) and AKS (`:912`) implement the full create path. The existing
  create script is the CLI expression of the same steps.
- `ClusterProvider.teardown(provider_config) -> None` (base docstring at `__init__.py:170`)
  is **scoped to "k8s-level resources", explicitly NOT the VM/cluster** (the minikube safety
  rule). Today GKE/AKS `teardown()` delete only the Postgres PV + disk (`cluster_provider.py:917`
  / `:1027`). **Nothing deletes the cluster today** — so dormancy needs its own primitive
  rather than overloading `teardown()`.
- Cluster admin UI exists (`docs/plans/done/cluster-admin-ui.md`) and already lists clusters
  and polls status — the natural home for the toggle.

## Design decisions

### 1. Mode A: the credential never touches the backend

Cluster create and delete both require **operator-grade** cloud rights (the stored
per-cluster credential deliberately cannot do cluster lifecycle: GKE's SA key has only
`roles/container.developer` + `compute.networkAdmin`; AKS's SP has no ARM role — today's
`teardown()` already deletes the disk with the operator's `DefaultAzureCredential`, not the
SP). Mode A supplies that right the same way cluster creation does today: the admin runs a
downloaded one-liner locally.

- **Disable** = a new templated script that deletes the cluster + Postgres disk via local
  `gcloud`/`az`, then POSTs `dormant` + the stripped `provider_config` to an update-callback.
- **Enable** = re-run the existing idempotent create script (`setup-*.sh.in`); the
  update-callback flips `dormant → active` and persists the freshly-enriched config (new
  endpoint/CA).

The backend neither holds nor brokers a cloud credential; it only hands out a templated
one-liner and accepts the callback. No change to the provider's Python `bootstrap()`.

### 2. New provider primitive `deprovision()`

Mode A's disable script needs a canonical description of *what to delete*. Add one method to
`ClusterProvider`, gated by a capability flag (mirrors `self_service_registration` /
`supports_app_deployment`):

```python
supports_dormancy = False  # providers that own a deletable cloud cluster set True

def deprovision(self, provider_config: dict) -> dict:
    """Delete the cloud cluster and every cost-bearing resource bootstrap() created,
    returning a provider_config stripped of the now-invalid runtime-identity fields so a
    later bootstrap() recreates cleanly. Must be idempotent. Default: raise
    NotImplementedError (only called when supports_dormancy is True)."""
    raise NotImplementedError
```

In Mode A this logic is expressed in the downloadable **script template** (local `gcloud`/
`az`), paralleling how `setup-*.sh.in` is the CLI expression of `bootstrap()`. The Python
`deprovision()` is still defined now (it is Mode B's entry point, `cluster-ui-cloud-login.md`)
and keeps the delete recipe in one authoritative place; the script template is generated to
match it.

Crucial detail: `bootstrap()`'s GKE/AKS **self-healing passthrough branch** short-circuits
when `provider_config` still carries a live credential (`sa_key` / `sp`) — it then assumes
the cluster exists and operates against its stored `endpoint`/`fqdn`, which would be dead
after a delete. Therefore the disable step **must strip the runtime-identity fields** (GKE:
`endpoint`, `ca_cert`, `sa_key`; AKS: `fqdn`, `ca_cert`, `sp`) while keeping the create-time
inputs (`project_id`/`subscription_id`, `location`, `resource_group`, `cluster_name`,
sizing/SKU fields). A recreated cluster gets a new endpoint IP + CA cert anyway, refreshed
from the create callback's reported config.

`same-as-backend` / `kubeconfig` leave `supports_dormancy = False`; the toggle is not
offered for them.

### 3. Status model

`provisioning_status` gains three **distinct** values (not a reuse of the existing `pending`
setup flow, whose semantics differ): `deprovisioning` (transient — disable script handed
out, not yet confirmed), `dormant` (terminal resting state, $0), `provisioning` (transient —
enable script handed out). `active=False`
throughout dormancy so the row is excluded from `get_allowed_clusters()` and job submit, but
it still shows in the admin list (which queries all clusters) so the Enable button is
reachable. No schema migration needed — `provisioning_status` is free-text `String(32)`.

The admin UI polls `provisioning_status` (it already does for the minikube flow) and renders
the pending/dormant states; the callback moves the row to the terminal state.

### 4. Safety: job-only clusters only; cancel-then-teardown for in-flight work

- The toggle is offered **only** for `supports_dormancy` providers, and is **hard-refused**
  for a cluster that hosts the app: the Disable button is absent (shown disabled with an
  explanatory tooltip — "This cluster hosts YmerFlow and cannot be disabled"), and the
  disable endpoint rejects it server-side as defense in depth. The app-hosting cluster
  carries app-deployment / Postgres-PV state; a pure job cluster has none. (Confirm the
  exact signal during implementation — likely `supports_app_deployment` + presence of an app
  namespace / Postgres PV.)
- **In-flight jobs: cancel-then-teardown** (user-chosen). On disable, before handing out the
  delete one-liner, find all `ProcessVersion` rows with `k8s_cluster_id == <this cluster>` in
  `queued`/`running` and cancel them via the existing cancel path (mark failed + delete the
  K8s Job). One click always succeeds; in-flight work is lost by design.

### 5. Idempotency and partial failure

The disable script must treat 404s as success (idempotent delete). If a run dies partway,
re-running finishes the job; if enable dies partway, re-running the idempotent create script
recreates/repairs. Status `failed` + stored error with the button re-armed to retry covers
partial failures without a bespoke recovery path (never swallow errors — CLAUDE.md rule 8).

## UX decisions

The cluster admin UI today (`frontend/src/ClustersAdminPanel.jsx`) is a table `Name | Type
| Namespace | Sort Order | Max Runtime | Status badge | [Edit]`, with status badges
Pending-setup (yellow) / Setup-failed (red) / Active (green) / Retired (grey), inactive rows
greyed via `text-muted`, and Edit as the only row action. Note **Retired** (`active:false`
but still provisioned — still billed) is distinct from **Dormant** (deleted, $0); dormancy
is a third status dimension, not a reuse of Retired.

1. **Control affordance** — a second inline row button beside Edit in the actions column:
   **Disable** shown only when the cluster is active, **Enable** shown only when dormant;
   Edit always present. Single-click (confirmation handled per decision below). This
   introduces the first multi-button row; the empty actions `<td>` is where it goes.

2. **Disable confirmation** — a confirm modal (net-new; no confirm dialogs exist today)
   stating the cluster will be deleted (billing → $0, re-enable takes several minutes) and
   showing the **count of queued/running jobs that will be cancelled**, with a single
   "Disable cluster" button. Implies a small backend preflight that returns the live
   queued/running job count for the cluster (`ProcessVersion` where `k8s_cluster_id ==
   <cluster>` and state in `queued`/`running`) — reused by the cancel-in-flight-jobs step.

3. **One-liner presentation & progress** — the Disable/Enable action opens a modal showing
   the copy-paste one-liner (same `<code>`-block + copy-button styling as the Add-Cluster
   forms); on close, progress is reflected **only by the row status badge**
   (`Deprovisioning`/`Provisioning` → `Dormant`/`Active`), with no persistent spinner view.
   Because the modal can be dismissed before copying, the Enable/Disable button must
   **reopen the same command modal** (same action token, no new operation started) whenever
   the row is mid-transition, so the admin can re-copy the command. No in-modal live polling
   is required — the table's existing status polling drives the badge.

4. **Downstream (submit) behaviour** — dormant clusters still appear in the submit-time
   cluster picker but **disabled/greyed with "(disabled — ask admin)"**, not hidden; they
   cannot be selected. A process or saved process-default pinned to a now-dormant cluster is
   **rejected at submit** with a clear message ("Cluster X is disabled — ask an admin to
   enable it, or choose another cluster"), never silently redirected to the default cluster.
   Backend implication: the picker feed (`available_clusters` / `get_allowed_clusters`,
   which today filter `active == True`) must include dormant clusters flagged
   non-selectable, and submit validation must reject a dormant `k8s_cluster_id`.

5. **App-host guard (UI)** — for an app-hosting cluster the Disable button is absent / shown
   disabled with the tooltip "This cluster hosts YmerFlow and cannot be disabled"; the
   backend disable endpoint rejects it too (see Design decision 4).

6. **Status badges** — distinct `provisioning_status` values drive distinct badges: `Active`
   (green), `Disabling…`/`Enabling…` (yellow, for `deprovisioning`/`provisioning`), `Dormant
   · $0` (dark — visibly distinct from grey `Retired`, which stays "still billed"), and a red
   `Disable failed`/`Enable failed` on transition failure with the row's button offering
   **Retry**. Folded into the existing badge logic in `ClustersAdminPanel.jsx`.

## Phases

1. **Provider contract** — add `supports_dormancy` flag + `deprovision()` to the
   `ClusterProvider` base (NotImplementedError default). Set the flag + implement/author the
   delete recipe for GKE and AKS (used to generate the script templates below).
2. **Disable script template** — new `teardown-gke.sh.in` / `teardown-aks.sh.in`: delete the
   cluster via `gcloud container clusters delete` / `az aks delete` and the Postgres disk,
   then POST `dormant` + stripped config.
3. **Update-callback endpoint** — admin-authed, keyed by cluster id: persists the reported
   `provider_config` and flips `provisioning_status`/`active` (dormant on disable, active on
   enable). A thin generalisation of today's register-callback.
4. **Status + safety** — the new `provisioning_status` values, the job-only/app-hosting
   guard, and the cancel-in-flight-jobs step (reuse the cancel-process-version machinery).
5. **Admin UI** — per the UX decisions above: inline Disable/Enable row buttons; the Disable
   confirm modal with live job count; the copy-paste command modal (reopenable mid-transition)
   with badge-only progress; the distinct status badges with Retry on failure; and the
   app-host guard (absent/disabled Disable button + tooltip).
6. **Submit-side** — include dormant clusters in the picker feed flagged non-selectable
   (greyed "(disabled — ask admin)"), and reject a submit pinned to a dormant
   `k8s_cluster_id` with a clear message (Design decision / UX decision 4).
7. **Docs** — cluster/registry docs + the provider contract docstrings; note that Mode A
   keeps all cloud credentials on the operator's machine.

## Open questions for the user

All Mode A UX decisions are settled (see the UX decisions section). None outstanding.
