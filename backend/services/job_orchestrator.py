from kubernetes_asyncio import client
from backend.services.k8s_client import k8s_clients, _parse_cpu_cores, _parse_memory_bytes
import base64
import json


def create_job_manifest(docker_image, batch_id, batch_index, process_id, version, process_type, parameters, resource_requests, deadline_seconds, project_id,
                         project_name, process_name,
                         cluster, storage_base, storage_kwargs,
                         registry_pull_credentials,
                         credential_strategy="static-key", expires_at=None, refresh_token=None):
    """Create K8s Job manifest (plus its per-Job registry pull Secret manifest) for process
    execution.

    cluster is the Cluster resolved via get_cluster_for_process_version() from the
    k8s_cluster_id chosen and validated at process-creation time (see
    docs/plans/multi-cluster-selection.md) — it supplies the k8s connection and namespace
    the job runs in. It does NOT supply the image registry: the pod's own image is
    environment.docker_image (a fully-qualified reference baked into the environment), and
    the REGISTRY_URL/REGISTRY_AUTH env vars used by build_frontend_plugin to pull/build
    further images come from the global settings.registry_url/settings.registry_auth (see
    docs/plans/cluster-registry-global-not-per-cluster.md).

    storage_base / storage_kwargs are resolved by ProcessVersion.run_task() from the project's
    StorageBackend via its StorageProtocolHandler — the handler is the single addressing authority
    (see docs/plans/per-project-storage-routing.md). storage_kwargs are **project-scoped** (never
    the backend's admin creds) and are handed to the pod as a single STORAGE_KWARGS_JSON env var;
    fsspec dispatches on the URL scheme in storage_base (s3/gs/…), so no protocol-specific code
    lives here or in the runner. This is cluster-agnostic: nothing is mounted from a per-cluster
    k8s secret, so a pod on a remote/GKE cluster gets its credentials directly.

    registry_pull_credentials is resolved by run_task() from the active RegistryBackend via its
    RegistryProtocolHandler.pull_credentials() — Design decision 4 in
    docs/plans/registry-backend-hooks.md ("mint per-Job, not a long-lived synced Secret"):
    `{"username", "password", "expires_at"}`. The per-Job `kubernetes.io/dockerconfigjson` Secret's
    `auths` key must match the registry host:port actually embedded in docker_image or the kubelet
    won't apply the credential to the pull — derived directly from docker_image itself (the segment
    before its first "/") rather than from any per-protocol config dict, since every
    RegistryProtocolHandler.image_url() is contractually required to produce a fully-qualified
    ref with a real, resolvable host in that exact position (that's what makes it pullable at all,
    by any registry — the same rule kubelet itself uses to route the pull). This avoids depending
    on protocol-specific config shapes (`host`/`port` are meaningful for docker-v2's self-hosted
    registry but don't exist in GAR's config, which addresses via `location`/`project_id`/
    `repository` instead) ever going out of sync with what image_url() actually produced.

    credential_strategy/expires_at/refresh_token also come from run_task(): for
    credential_strategy="short-lived" it mints a fresh per-job credential (already folded into
    storage_kwargs) + an opaque refresh token so the runner can re-mint mid-job. For the default
    "static-key" strategy expires_at/refresh_token are None and the pod simply keeps using the
    project-scoped kwargs it was launched with.

    Returns (job_manifest, job_name, secret_manifest) — secret_manifest is the per-Job image-pull
    Secret manifest; the caller (create_job) is responsible for actually creating it in K8s, after
    the Job itself (so it can own-reference the Job's UID for GC — see create_job).
    """
    from backend.config import settings

    # The Job name is the batch's UUID, used verbatim (also the storage {batch_id} dir in plan 05).
    # Identity lives in k8s metadata (labels/annotations), not the name — see the labels/annotations
    # on the pod template and Job below. This replaces the old `process-{id}-v{version}` scheme.
    job_name = batch_id

    # Build environment variables
    env_vars = [
        client.V1EnvVar(name="PROCESS_TYPE", value=process_type),
        client.V1EnvVar(name="PROCESS_ID", value=str(process_id)),
        client.V1EnvVar(name="VERSION", value=str(version)),
        client.V1EnvVar(name="PROJECT_ID", value=str(project_id)),
        # The batch's UUID (also this Job's name). The runner uses it as the per-attempt dir in the
        # content-addressed store: a fan-out fragment writes fragments/{hash}/{BATCH_ID}/… + its
        # fragments/{hash}/info.json commit marker (see fragment-store.md "On-disk layout").
        client.V1EnvVar(name="BATCH_ID", value=str(batch_id)),
        client.V1EnvVar(name="PARAMETERS_JSON", value=json.dumps(parameters)),
        # The already-known PUBLIC backend URL (= ${SERVER_URL}/api in prod, see
        # prod/runall-production.sh) — the SAME address the frontend reaches the backend on, through
        # the nginx /api proxy. Must be a public URL, not the in-cluster "backend-service" Service
        # name: process pods run on arbitrary clusters (remote AKS/GKE) where that name does not
        # resolve. The only pod->backend caller today is the short-lived storage-credential refresher
        # (ymerflow_runner.storage_credential_refresher); it was failing every refresh on remote
        # Azure clusters, so SAS tokens died at their 1h expiry and long jobs couldn't write outputs.
        # Same cross-cluster reasoning as the registry's public-vs-direct address split.
        client.V1EnvVar(name="BACKEND_URL", value=settings.backend_base_url.rstrip("/")),
        client.V1EnvVar(name="STORAGE_BASE", value=storage_base),
        client.V1EnvVar(name="STORAGE_KWARGS_JSON", value=json.dumps(storage_kwargs)),
        # The whole-run wall-clock budget T (== this pod's active_deadline_seconds; all P batch
        # pods get the same T, un-scaled by batch size). The runner divides it evenly across the
        # fragments in this batch and enforces that per-fragment budget in-loop so one runaway
        # fragment can't starve its batch-mates. See docs/plans/parallelization/04-...
        client.V1EnvVar(name="DEADLINE_SECONDS", value=str(deadline_seconds)),
    ]

    # Expose the pod's real CPU/memory limit so in-pod code (e.g. SimPEG's
    # detect_cpu_availability) sizes its process pool to the pod's quota, not the whole
    # node's core count. The pod runs with limits == requests (see container spec below), so
    # resource_requests is authoritative. CPU_LIMIT is decimal cores (e.g. "3.5"); RAM_LIMIT
    # is integer bytes (e.g. "8589934592" for 8Gi), exposed for a future memory-aware worker
    # cap (no consumer yet). When resource_requests is None the vars are omitted and the pod
    # falls back to cgroup detection.
    if resource_requests:
        cpu = resource_requests.get("cpu")
        if cpu:
            env_vars.append(client.V1EnvVar(
                name="CPU_LIMIT", value=str(_parse_cpu_cores(str(cpu)))))
        mem = resource_requests.get("memory")
        if mem:
            env_vars.append(client.V1EnvVar(
                name="RAM_LIMIT", value=str(_parse_memory_bytes(str(mem)))))

    # Add registry configuration if available (global — the runner images only exist wherever
    # docker/build.sh pushed them, so every cluster reaches the same one registry)
    if settings.registry_url:
        env_vars.append(client.V1EnvVar(name="REGISTRY_URL", value=settings.registry_url))
    if settings.registry_auth:
        env_vars.append(client.V1EnvVar(name="REGISTRY_AUTH", value=settings.registry_auth))

    # Frontend-plugin build configuration. The host's shared-singleton versions are injected here
    # (the plugin does not get to choose them); the source mode + local source dir + registry are
    # passed through so build_frontend_plugin resolves the plugin per PLUGIN_NPM_SOURCE_MODE
    # (local-first, registry, or both).
    # Volumes / mounts injected for specific process types (e.g. the plugin npm source dir).
    extra_volumes = []
    extra_volume_mounts = []

    if process_type == "build_frontend_plugin":
        try:
            from ymerflow_plugin_build import HOST_SHARED_VERSIONS
            shared_versions = HOST_SHARED_VERSIONS
        except Exception:
            shared_versions = {}
        env_vars.append(client.V1EnvVar(
            name="PLUGIN_SHARED_VERSIONS", value=json.dumps(shared_versions)))
        source_mode = getattr(settings, "plugin_npm_source_mode", None)
        if source_mode:
            env_vars.append(client.V1EnvVar(
                name="PLUGIN_NPM_SOURCE_MODE", value=source_mode))
        npm_source_dir = getattr(settings, "plugin_npm_source_dir", None)
        if npm_source_dir:
            env_vars.append(client.V1EnvVar(
                name="PLUGIN_NPM_SOURCE_DIR", value=npm_source_dir))
        if getattr(settings, "plugin_npm_registry", None):
            env_vars.append(client.V1EnvVar(
                name="PLUGIN_NPM_REGISTRY", value=settings.plugin_npm_registry))

        # Mount the admin-populated, server-local npm source directory into the build pod so the
        # build can resolve name@version from it (it never fetches plugin source from the public
        # registry). Without this, resolve_npm_source() raises PluginBuildError in-pod because the
        # directory is absent. The volume source is configurable; "" / "none" disables it (the local
        # build path used by tests does not need it).
        vol_type = (getattr(settings, "plugin_npm_source_volume_type", "") or "").lower()
        vol_source = getattr(settings, "plugin_npm_source_volume_source", None)
        if npm_source_dir and vol_type in ("pvc", "hostpath") and vol_source:
            vol_name = "plugin-npm-source"
            if vol_type == "pvc":
                volume = client.V1Volume(
                    name=vol_name,
                    persistent_volume_claim=client.V1PersistentVolumeClaimVolumeSource(
                        claim_name=vol_source, read_only=True),
                )
            else:  # hostpath
                volume = client.V1Volume(
                    name=vol_name,
                    host_path=client.V1HostPathVolumeSource(
                        path=vol_source, type="Directory"),
                )
            extra_volumes.append(volume)
            extra_volume_mounts.append(client.V1VolumeMount(
                name=vol_name, mount_path=npm_source_dir, read_only=True))

    env_vars.append(client.V1EnvVar(name="CREDENTIAL_STRATEGY", value=credential_strategy))

    if credential_strategy == "short-lived":
        # The initial minted credential is already folded into STORAGE_KWARGS_JSON above; here we
        # add only the opaque refresh token + its expiry so runner.py can fork a refresher
        # subprocess that re-mints protocol-general kwargs via the
        # /internal/.../storage-credentials/refresh endpoint before the credential expires. Injected
        # as plaintext env (not a k8s secret) — short-lived by design and unique to this job.
        env_vars.extend([
            client.V1EnvVar(name="STORAGE_CREDENTIALS_EXPIRES_AT", value=expires_at.isoformat() if expires_at else ""),
            client.V1EnvVar(name="STORAGE_REFRESH_TOKEN", value=refresh_token),
        ])

    # Only genuine K8s resources go into the container's requests/limits — `parallelism` is a
    # backend-only concurrency knob that travels in the same resource_requests dict.
    k8s_resources = {k: v for k, v in (resource_requests or {}).items()
                     if k in ("cpu", "memory", "ephemeral-storage")} or None

    # Container spec
    container = client.V1Container(
        name="process",
        image=docker_image,
        image_pull_policy="IfNotPresent",  # Already-present local images skip the pull; anything
                                            # missing (e.g. on a fresh remote cluster) is pulled
                                            # from the registry using image_pull_secrets below.
        # No command override: each image bakes its own correct ENTRYPOINT. Post-split images use
        # `python -u -m ymerflow_runner`; pre-split images use `python -u /app/runner.py`. Overriding
        # the command here forced the module invocation onto old images, whose `ymerflow_runner`
        # package has no __main__.py, breaking every process in a pre-refactor environment. Letting
        # the baked ENTRYPOINT run keeps both old and new environments working. The runner takes all
        # its input from env vars (below), not argv, so there is nothing to pass on the command line.
        env=env_vars,
        volume_mounts=extra_volume_mounts or None,
        resources=client.V1ResourceRequirements(
            # `parallelism` rides inside resource_requests (it is a resource the user sets next to
            # cpu/memory) but it is a BACKEND concurrency knob, not a K8s resource — the kubelet
            # would reject it in a container's requests/limits. Strip it (and anything else that
            # isn't a real k8s resource) here; the pod is sized per-fragment, independent of P.
            requests=k8s_resources,
            limits=k8s_resources  # Same as requests for now
        )
    )

    # Per-Job image-pull Secret (Design decision 4, docs/plans/registry-backend-hooks.md): minted
    # fresh here from run_task()'s pull_credentials() call rather than referencing a long-lived
    # synced Secret, so a Job's pull credential is only ever as old as the Job itself. Name is
    # deterministic from job_name (job_name is already `process-{process_id}-v{version}`, well
    # within K8s's 253-char Secret name limit even with this suffix). The "auths" server key must
    # match the host:port actually embedded in docker_image (see docstring above) — taking the
    # segment before its first "/" works for any registry (docker-v2's "host:port", GAR's
    # "location-docker.pkg.dev", ACR's "*.azurecr.io", ECR's "*.dkr.ecr.*.amazonaws.com", …) since
    # that's where every valid image reference's host lives, by the OCI distribution spec itself.
    pull_secret_name = f"{job_name}-registry-pull"
    registry_server = docker_image.split("/", 1)[0]
    pull_username = registry_pull_credentials.get("username") or ""
    pull_password = registry_pull_credentials.get("password") or ""
    dockerconfigjson = json.dumps({
        "auths": {
            registry_server: {
                "username": pull_username,
                "password": pull_password,
                "auth": base64.b64encode(f"{pull_username}:{pull_password}".encode()).decode(),
            }
        }
    })
    secret_manifest = client.V1Secret(
        api_version="v1",
        kind="Secret",
        metadata=client.V1ObjectMeta(name=pull_secret_name),
        type="kubernetes.io/dockerconfigjson",
        data={".dockerconfigjson": base64.b64encode(dockerconfigjson.encode()).decode()},
    )

    # Selectable identity labels (id-safe: used by the orphan-sweep selector and `kubectl -l …`)
    # and human-readable annotations (never selected on, so charset/length is unconstrained).
    # These carry identity that used to be encoded in the Job name. Labels must satisfy k8s's
    # value syntax (≤63 chars, [a-z0-9A-Z._-]); UUIDs/ints/project ids all qualify.
    identity_labels = {
        "app": "ymerflow-process",
        "project_id": str(project_id),
        "process_id": str(process_id),
        "version": str(version),
        "batch_index": str(batch_index),
    }
    identity_annotations = {
        "ymerflow.io/project_name": project_name or "",
        "ymerflow.io/process_name": process_name or "",
    }

    # Pod template
    pod_template = client.V1PodTemplateSpec(
        metadata=client.V1ObjectMeta(
            labels=dict(identity_labels),
            annotations=dict(identity_annotations),
        ),
        spec=client.V1PodSpec(
            restart_policy="Never",
            containers=[container],
            volumes=extra_volumes or None,
            image_pull_secrets=[client.V1LocalObjectReference(name=pull_secret_name)],
        )
    )

    # Job spec
    job_spec = client.V1JobSpec(
        template=pod_template,
        backoff_limit=0,  # No retries
        active_deadline_seconds=deadline_seconds,
        ttl_seconds_after_finished=3600  # Cleanup after 1 hour
    )

    # Job with Kueue queue label plus the selectable identity labels / human-readable annotations.
    job = client.V1Job(
        api_version="batch/v1",
        kind="Job",
        metadata=client.V1ObjectMeta(
            name=job_name,
            labels={"kueue.x-k8s.io/queue-name": "ymerflow-queue", **identity_labels},
            annotations=dict(identity_annotations),
        ),
        spec=job_spec
    )

    # Add suspend flag for Kueue
    job.spec.suspend = True

    return job, job_name, secret_manifest


async def create_job(docker_image, batch_id, batch_index, process_id, version, process_type, parameters, resource_requests, deadline_seconds, project_id,
                      project_name, process_name,
                      cluster, storage_base, storage_kwargs,
                      registry_pull_credentials,
                      credential_strategy="static-key", expires_at=None, refresh_token=None):
    """Create K8s job for process execution on the given Cluster, plus its per-Job registry
    pull Secret (Design decision 4, docs/plans/registry-backend-hooks.md).

    The Job is named by batch_id (the batch's UUID); process/version/project identity is carried
    in k8s labels/annotations rather than the name."""

    # Create manifests
    job_manifest, job_name, secret_manifest = create_job_manifest(
        docker_image, batch_id, batch_index, process_id, version, process_type, parameters, resource_requests, deadline_seconds, project_id,
        project_name, process_name,
        cluster, storage_base, storage_kwargs,
        registry_pull_credentials,
        credential_strategy=credential_strategy, expires_at=expires_at, refresh_token=refresh_token
    )

    k8s_client = k8s_clients.get(cluster)

    # Create the Job first so we know its UID, then create the Secret owned by it. The Job is
    # created suspended (Kueue admission — spec.suspend=True above) and already carries its own
    # ttl_seconds_after_finished=3600 for self-cleanup, so there's a real window between Job
    # creation and pod scheduling; the pod template above already references this deterministic
    # Secret name regardless of exactly when in that window the Secret itself gets created. The
    # owner reference is what makes the per-Job pull Secret actually ephemeral (Design decision 4:
    # "a Job's pull credential is only ever as old as the Job itself") — without it, per-Job
    # secrets would never be cleaned up and would accumulate forever in the jobs namespace, since
    # nothing else ever deletes them explicitly. Kubernetes garbage-collects the Secret
    # automatically whenever the owning Job is deleted, whether by the Job's own TTL controller or
    # an explicit kill (delete_job).
    created_job = await k8s_client.create_job(job_manifest)
    secret_manifest.metadata.owner_references = [client.V1OwnerReference(
        api_version="batch/v1",
        kind="Job",
        name=job_name,
        uid=created_job.metadata.uid,
        controller=True,
        block_owner_deletion=True,
    )]
    await k8s_client.create_secret(secret_manifest)

    return job_name


async def get_job_status(job_name, k8s_client):
    """Get current job status on the cluster owning k8s_client."""
    status = await k8s_client.get_job_status(job_name)

    if status.succeeded:
        return "succeeded"
    elif status.failed:
        return "failed"
    elif status.active:
        return "running"
    else:
        return "pending"
