# Cluster provider dispatch-readiness and client-cache eviction

## Overview

Two small, provider-agnostic extension seams on the cluster-provider interface. Neither adds a
feature to the host; both exist so that a provider whose cluster's reachability or connection
configuration is **not static** can participate correctly in job dispatch:

1. **`ClusterProvider.ensure_ready(cluster, db)`** — an async hook the host awaits in the
   background dispatch path, immediately before a job is submitted to a cluster, giving a provider
   a single well-defined place to perform any asynchronous preparation of the target cluster.
   Default: no-op.
2. **`K8sClientRegistry.evict(cluster_id)`** — a public method to drop the cached k8s client for a
   cluster, so that if a provider changes a cluster's connection configuration at runtime the next
   use rebuilds the client from the current `provider_config` instead of a stale cached one.

Both default to inert behaviour. Every existing provider is unaffected: the base `ensure_ready`
returns `None`, and no code calls `evict()` unless a provider chooses to.

## Motivation

The host currently assumes a cluster's connection details in `provider_config` are fixed for the
life of the backend process and that the cluster is reachable the moment a `Cluster` row is
`active`. There is no awaitable point in the dispatch path at which a provider can be told
"a job is about to be dispatched to you — make sure you are ready," and no supported way to
invalidate a cached client when a provider mutates `provider_config`. These two seams close both
gaps generically, without the host taking any position on *why* a provider might need them.

## What already exists (confirmed by reading the code)

- **`connect()` is synchronous, cached per `cluster.id`, and reached from the submit HTTP path.**
  `K8sClientRegistry.get()` (`backend/services/k8s_client.py:689-695`) calls
  `provider.connect(cluster.provider_config, cluster.namespace)` only on a cache miss and memoises
  the result for the process lifetime. `get()` is called both at submit
  (`backend/models/process.py:495`, inside the HTTP request, via `node_capacity`) and at dispatch
  (`backend/services/job_orchestrator.py:318`). The client it returns defers its real API
  connection to `_ensure_initialized()` (`k8s_client.py:226-252`), first triggered on the first
  real API call in `create_job`.
- **Dispatch runs in a detached background task.** `create_queued` fires
  `asyncio.create_task(version_obj.run_task(username))` (`backend/models/process.py:543`);
  `run_task` (`:1559+`) resolves the cluster via `get_cluster_for_process_version` (`:1630-1631`)
  and calls `create_job` per batch (`:1883-1903`). Blocking/awaiting here does **not** block the
  HTTP response.
- **`node_capacity()` is the only async provider method called at submit** (`process.py:494-495`);
  it is *not* re-called at dispatch.

## Design decisions

### 1. `ensure_ready` is a new method, not an overload of `connect()`

`connect()` is the wrong seam to carry "prepare the cluster," for five reasons, each grounded in
the code above:

- It is reached from the **submit HTTP path** (`process.py:495`), where a long preparation step
  would block the request.
- It is **synchronous**; making it awaitable would force `K8sClientRegistry.get()` and every
  `k8s_clients.get()` call site to become async — a far wider change than one new method.
- It is **cache-gated** (fires once per `cluster.id`, usually already warmed at submit), so it is
  not a reliable per-dispatch trigger.
- It is a **cheap, side-effect-free handle-builder** (connection is deferred); overloading it with
  an expensive, stateful action conflates two meanings.
- It receives only `(provider_config, namespace)` — **no `db` and no cluster row**, so it cannot
  read/update/persist cluster state.

`ensure_ready(cluster, db)` instead receives the full cluster row and a db session, runs in the
background dispatch task (so it may await long work), and is called **once per dispatch**
unconditionally:

```python
# backend/services/cluster_providers/__init__.py  (base ClusterProvider)
async def ensure_ready(self, cluster, db):
    """Called in the background dispatch path, immediately before the cluster's
    k8s client is used, to let a provider perform any asynchronous preparation of
    the target cluster. Default: no-op. A provider that overrides this may update
    and persist `cluster.provider_config`; if it changes connection details it
    should call `k8s_clients.evict(cluster.id)` so the next client build is fresh."""
    return None
```

Call site in `run_task`, before the `create_job` loop:

```python
provider = get_cluster_provider(cluster.cluster_type)
await provider.ensure_ready(cluster, db)
```

### 2. `evict` is the pairing primitive for runtime config changes

`K8sClientRegistry` memoises one client per `cluster.id` for the process lifetime. If a provider's
`ensure_ready` (or any provider action) rewrites `provider_config` with new connection details, the
cached client is stale. Expose a public eviction so providers do not reach into private state:

```python
# backend/services/k8s_client.py  (K8sClientRegistry)
def evict(self, cluster_id):
    """Drop the cached client for a cluster so the next get() rebuilds it from the
    current provider_config. For providers whose connection config changes at runtime."""
    self._clients.pop(cluster_id, None)
```

The two compose: a provider updates `provider_config`, calls `k8s_clients.evict(cluster.id)`, and
the subsequent `k8s_clients.get()` in `create_job` rebuilds a current client through the ordinary
synchronous `connect()`. `connect()` stays dumb and sync; `ensure_ready()` owns any preparation.

## Phases

1. **`ensure_ready` hook** — add the base no-op method to `ClusterProvider`
   (`backend/services/cluster_providers/__init__.py`) and the single `await provider.ensure_ready`
   call in `run_task` (`backend/models/process.py`), before the `create_job` loop. Errors
   propagate (CLAUDE.md rule 8); a failing `ensure_ready` fails the version with the surfaced error.
2. **`evict` method** — add `K8sClientRegistry.evict(cluster_id)`
   (`backend/services/k8s_client.py`).
3. **Docs** — document both as provider extension points in
   `docs/architecture/overview.md` / the provider-interface docs: when a provider would implement
   `ensure_ready`, and the `ensure_ready` → mutate config → `evict` → next `get()` rebuild cycle.

## Non-goals

- No new columns on `Cluster`, no migration.
- No change to `get_allowed_clusters`, submit-time capacity validation, or the dispatch flow beyond
  the single awaited call.
- No feature behaviour in the host: both seams are inert unless a provider opts in.

## Open questions for the user

1. **Call placement** — `await provider.ensure_ready` once in `run_task` before the `create_job`
   loop (one call per version), versus at the top of `create_job` (one call per batch, relying on
   provider-side idempotency). Leaning: once in `run_task`.
2. **Signature** — `ensure_ready(self, cluster, db)` (host-managed session, provider must not
   commit unrelated work) versus `ensure_ready(self, cluster)` (provider opens its own session).
   Leaning: pass `db` for consistency with other model-layer calls.
