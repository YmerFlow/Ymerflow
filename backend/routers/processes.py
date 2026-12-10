from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from sqlalchemy.orm import selectinload
from typing import Dict, Any, Optional
from datetime import datetime
from pydantic import BaseModel, Field
import asyncio
import json
import logging

from backend.database import get_db
from backend.models import Process, ProcessVersion, ProcessLog, Project, Environment
from backend.services.auth_service import get_current_user, AuthContext, require_project_member, resolve_project_for_read, ProjectReadAccess, redact_project_id, authenticate_token, _is_project_member
from backend.services.websocket_service import ws_manager

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Processes"])


class ResourceRequests(BaseModel):
    cpu: str = Field("1000m", description="CPU request in Kubernetes notation, e.g. '500m' (0.5 cores) or '4' (4 cores). Default 1 CPU is fine for imports/processing; inversions require significantly more — set based on dataset size and available environment resources.")
    memory: str = Field("2Gi", description="Memory request, e.g. '512Mi' or '4Gi'. Default 2Gi is fine for imports/processing; inversions require significantly more — set based on dataset size and available environment resources.")
    ephemeral_storage: str = Field("10Gi", alias="ephemeral-storage", description="Temporary disk space for the job")
    parallelism: int = Field(1, ge=1, description="Maximum number of pods to spread this run across (concurrency ceiling P). Only bites for a fan-out (per-part) process: the runnable fragments are dealt round-robin across min(P, n_fragments) batches, each one pod looping its fragments sequentially. P=1 runs everything in one looping pod. P is a ceiling, not a guarantee — Kueue admits as many batch pods as cluster quota allows. Pod SIZE (cpu/memory) is independent of P.")

    model_config = {"populate_by_name": True}


class Ref(BaseModel):
    """Reference to an environment/cluster/similar object — {id, [name]}. The same shape is
    used for both reads (GET responses) and writes (POST bodies): a value read from a GET can
    be forwarded verbatim into a subsequent POST. Only `.id` is ever read server-side — `name`
    is surplus on input and silently ignored, never validated against."""
    id: str = Field(..., description="ID of the referenced object.")
    name: Optional[str] = Field(None, description="Ignored on input — present only because this is the same shape returned by GET.")

    model_config = {"extra": "ignore"}


class ProcessCreate(BaseModel):
    type: str = Field(..., description="Process type key, e.g. 'aem_processing' or 'aem_inversion'. Obtain valid types from get_environment_process_types.")
    environment: Ref = Field(..., description="Environment this job runs in — {id, [name]}. Obtain from list_environments (pass the object straight through, or just {\"id\": ...}).")
    name: Optional[str] = Field(None, description="Human-readable display name. Defaults to '<type>-process' if omitted.")
    params: Dict[str, Any] = Field(default_factory=dict, description="Process-type-specific input parameters. The required keys and their types are defined by the process type's JSON Schema (from get_environment_process_types). Dataset URLs from search_datasets can be passed here for input_data fields.")
    id: Optional[str] = Field(None, description="Existing process ID. When provided, creates a new version of that process instead of a new process record. Omit to create a fresh process.")
    resource_requests: Optional[ResourceRequests] = Field(None, description="Kubernetes resource requests for the job pod. IMPORTANT: always set this explicitly for inversions — the defaults (1 CPU, 2Gi RAM) are only suitable for imports and light processing. For inversions, determine the appropriate CPU and memory based on your dataset size and available environment resources before submitting.")
    deadline_seconds: int = Field(3600, description="Maximum wall-clock time in seconds before the job is killed. Default 3600s (1h) is fine for imports and processing. IMPORTANT: inversions routinely run for hours — a job killed by its deadline produces NO output. Estimate the required time based on your dataset size and set this explicitly before submitting an inversion.")
    cluster: Optional[Ref] = Field(None, description="Cluster to run this job on — {id, [name]}. Obtain from available_clusters. If omitted, the first cluster allowed for this request (by sort_order) is used automatically.")
    fragmentable: Optional[bool] = Field(None, description="Fan-out mode, only meaningful for process types whose schema declares x-fragmentable: 'optional'. True = run one fragment per input part (fan-out); False = one whole-dataset run. Omit (null) to use the type's default (x-fragmentable-default). Ignored for 'always'/'never'/untagged types.")

    model_config = {"extra": "allow", "populate_by_name": True}


@router.post("/projects/{project_id}/process", operation_id="create_process", summary="Submit a job (import, processing, inversion, or any other type)")
async def create_process(
    proc: ProcessCreate,
    project: Project = Depends(require_project_member),
    auth: AuthContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Submit any type of job — data import, processing, inversion, forward modelling, etc.

    The process type determines what the job does; all types are submitted through this
    single endpoint. Use list_environments + get_environment_process_type to discover
    available types and build the correct params dict.

    The job is queued and runs asynchronously in Kubernetes. Returns immediately with
    {"id": "<process_id>", "versions": [{"version": <n>}]}. State and outputs are NOT
    included — poll get_process(project_id, process_id) until versions[-1].state is 'done' or 'failed'.

    BEFORE SUBMITTING — retry vs. new process:
    - If you are retrying a failed job or correcting its parameters, you MUST pass the
      original process 'id'. Do NOT create a new process — that loses history and clutters
      the project.
    - Omit 'id' ONLY when starting a genuinely new workflow with no prior attempt.

    Versions:
    - Omit 'id' in the body to create a brand-new process (version 1).
    - 'id' (existing process UUID): Required when retrying a failed job or correcting
      parameters — pass the failed process's 'id' to append a new version to the same
      record. Creating a new process instead of a new version loses history and clutters
      the project. Use clone_process_version for small param tweaks on a completed job.
    - Save the returned 'id' and 'version'; you will need them when polling and fetching logs.

    RESOURCE SIZING — you MUST set resource_requests and deadline_seconds explicitly for inversions:
    - Imports / light processing: defaults are fine (1 CPU, 2Gi RAM, deadline 3600s).
    - Inversions: NEVER use defaults. Before submitting, reason about your dataset size and
      set cpu, memory, and deadline_seconds accordingly. A job killed by its deadline or
      OOM-killed produces NO output and must be restarted from scratch.

    For input_data fields (schema property with x-format: dataset), pass the `info_url` field
    from get_dataset — NOT the 'url' field and NOT the /projects/{project_id}/dataset/{id} URL
    from get_process outputs directly.
    On failure, call get_process_logs(project_id, process_id, version) to diagnose.
    """
    environment_id = proc.environment.id
    stmt = select(Environment).where(Environment.id == environment_id)
    result = await db.execute(stmt)
    environment = result.scalar_one_or_none()
    if not environment:
        raise HTTPException(status_code=400, detail="Valid environment_id is required")

    # An environment is runnable only if it is readable from this process's own project
    # (super/public, or project-local) — never another tenant's private image.
    from backend.routers.environments import _can_read_environment
    if not await _can_read_environment(environment, project.id, auth, db):
        raise HTTPException(status_code=403, detail="Environment is not available in this project")

    # Convert Pydantic model back to dict for create_queued (existing contract)
    proc_dict = proc.model_dump(by_alias=True, exclude_none=True)

    process, version = await Process.create_queued(
        db=db,
        proc=proc_dict,
        project_id=project.id,
        environment_id=environment_id,
        username=auth.user.username
    )

    return {"id": process.id, "versions": [{"version": version}]}


@router.get("/projects/{project_id}/processes", operation_id="list_processes", summary="List data processing jobs")
async def list_processes(
    access: ProjectReadAccess = Depends(resolve_project_for_read),
    verbose: bool = Query(False, include_in_schema=False),
    created_after: Optional[datetime] = Query(None, include_in_schema=False),
    db: AsyncSession = Depends(get_db)
):
    """List processes (jobs) in a project — one short summary row per process.

    Each row is: {id, name, type, latest_version, latest_state, n_versions} where
    'type'/'latest_state' come from the most recent version. This is deliberately terse
    so the whole project fits in a small response — it does NOT include per-version
    parameters or outputs.

    To drill into one process:
    - get_process(project_id, process_id) — the process plus its version-summary rows.
    - get_process_version(project_id, process_id[, version]) — full detail (parameters,
      resources, cluster, …) for one version; defaults to the latest.
    - get_process_version_outputs(project_id, process_id[, version]) — just that
      version's output dataset URLs; defaults to the latest.

    To poll a run submitted via create_process: call get_process and read
    versions[-1].state until it is 'done' or 'failed'.

    Logs are not included — use get_process_logs for paginated log access.

    (The frontend calls this with ?verbose=true to get the full per-version payload;
    that flag is not exposed to MCP tools.)

    `created_after` (frontend-only, not exposed to MCP) scopes the result to the
    incremental-refetch window: only processes that have a version with
    `created_at >= created_after` are returned, and each such process carries only its
    post-watermark versions. Every version that can still change has `created_at >=` the
    client's watermark, so the window is guaranteed complete. The response shape is
    identical (process-grouped `versions[]`); only which versions appear differs. With no
    `created_after` this is the full historical load. See
    docs/plans/incremental-process-list-refetch.md.
    """
    # relationship.and_() filters the *loaded* collection, so to_dict(verbose=True) sees
    # only the post-watermark versions; .any() keeps the process out entirely if none of
    # its versions are in the window. Filtering in Python would re-load every version and
    # defeat the point.
    ver_filter = ProcessVersion.created_at >= created_after if created_after is not None else None
    conds = [Process.project_id == access.project.id]
    if ver_filter is not None:
        conds.append(Process.versions.any(ver_filter))
    versions_rel = Process.versions.and_(ver_filter) if ver_filter is not None else Process.versions

    stmt = select(Process).options(
        selectinload(versions_rel).selectinload(ProcessVersion.datasets),
        selectinload(versions_rel).selectinload(ProcessVersion.tags),
        selectinload(versions_rel).selectinload(ProcessVersion.cluster),
        selectinload(versions_rel).selectinload(ProcessVersion.environment),
        selectinload(versions_rel).selectinload(ProcessVersion.batches),
    ).where(*conds)

    result = await db.execute(stmt)
    processes = result.scalars().all()

    # Free the pooled connection before serialize+send (see docs/plans/done/db-pool-commit-before-k8s-io.md).
    await db.commit()

    return redact_project_id([p.to_dict(verbose=verbose) for p in processes], access)


@router.get("/projects/{project_id}/process/{process_id}", operation_id="get_process", summary="Get a single process by ID")
async def get_process(
    process_id: str,
    access: ProjectReadAccess = Depends(resolve_project_for_read),
    verbose: bool = Query(False, include_in_schema=False),
    db: AsyncSession = Depends(get_db)
):
    """Get one process and its version-summary rows.

    Returns {id, name, type, latest_version, latest_state, versions: [...]} where each
    entry in 'versions' is a short row: {version, type, state, started_at, completed_at,
    run_length, has_outputs}. This is the "list the versions of a process" tool — it does
    NOT include per-version parameters or outputs.

    Use this instead of list_processes once you have a process ID (e.g. from
    create_process). After create_process returns an id, poll this endpoint until
    versions[-1].state becomes 'done' or 'failed'.

    Then drill in:
    - get_process_version(project_id, process_id[, version]) — full detail (parameters,
      resources, cluster, …) for one version; defaults to the latest.
    - get_process_version_outputs(project_id, process_id[, version]) — that version's
      output dataset URLs; defaults to the latest.

    'type' is per-version (each run records its own) — read it from a version row, not
    the process. Returns 404 if the process is not found or not in the given project.
    Logs are not included — use get_process_logs for paginated log access.

    (The frontend calls this with ?verbose=true to get the full per-version payload;
    that flag is not exposed to MCP tools.)
    """
    stmt = select(Process).options(
        selectinload(Process.versions).selectinload(ProcessVersion.datasets),
        selectinload(Process.versions).selectinload(ProcessVersion.tags),
        selectinload(Process.versions).selectinload(ProcessVersion.cluster),
        selectinload(Process.versions).selectinload(ProcessVersion.environment),
        selectinload(Process.versions).selectinload(ProcessVersion.batches),
    ).where(Process.id == process_id)
    result = await db.execute(stmt)
    process = result.scalar_one_or_none()

    if not process or process.project_id != access.project.id:
        raise HTTPException(status_code=404, detail="Process not found")

    # Free the pooled connection before serialize+send (see docs/plans/done/db-pool-commit-before-k8s-io.md).
    await db.commit()

    return redact_project_id(process.to_dict(verbose=verbose, include_versions=True), access)


async def _load_process_version(
    db: AsyncSession, project_id: str, process_id: str, version: Optional[int]
) -> ProcessVersion:
    """Load one ProcessVersion (with the relationships to_detail_dict/build_outputs need),
    verifying the process belongs to the project. When `version` is None, resolves to the
    latest (highest) version. Raises 404 if the process or version is not found.
    """
    proc_result = await db.execute(select(Process).where(Process.id == process_id))
    process = proc_result.scalar_one_or_none()
    if not process or process.project_id != project_id:
        raise HTTPException(status_code=404, detail="Process not found")

    stmt = select(ProcessVersion).options(
        selectinload(ProcessVersion.datasets),
        selectinload(ProcessVersion.tags),
        selectinload(ProcessVersion.cluster),
        selectinload(ProcessVersion.environment),
        selectinload(ProcessVersion.batches),
    ).where(ProcessVersion.process_id == process_id)
    if version is not None:
        stmt = stmt.where(ProcessVersion.version == version)
    else:
        stmt = stmt.order_by(ProcessVersion.version.desc()).limit(1)

    pv = (await db.execute(stmt)).scalar_one_or_none()
    if not pv:
        raise HTTPException(status_code=404, detail="Process version not found")
    return pv


@router.get(
    "/projects/{project_id}/process/{process_id}/version",
    operation_id="get_process_version",
    summary="Get one process version's full detail (parameters, resources, cluster)",
)
async def get_process_version(
    process_id: str,
    version: Optional[int] = Query(
        None, description="Version number to fetch. Omit to get the latest (highest) version."
    ),
    access: ProjectReadAccess = Depends(resolve_project_for_read),
    db: AsyncSession = Depends(get_db),
):
    """Full detail for a single process version — everything except outputs.

    Returns {version, type, state, parameters, dependencies, resource_requests,
    deadline_seconds, environment, cluster, tags, started_at, completed_at, run_length}.
    Outputs are omitted to keep the response small; fetch them separately with
    get_process_version_outputs when the version is 'done'.

    'version' is optional — omit it to get the latest version (the usual case when
    inspecting the run you just submitted). Use get_process first to see which versions
    exist. Returns 404 if the process or the requested version is not found.
    """
    pv = await _load_process_version(db, access.project.id, process_id, version)
    # Free the pooled connection before serialize+send (see docs/plans/done/db-pool-commit-before-k8s-io.md).
    await db.commit()
    return redact_project_id(pv.to_detail_dict(access.project.id), access)


@router.get(
    "/projects/{project_id}/process/{process_id}/version/outputs",
    operation_id="get_process_version_outputs",
    summary="Get one process version's output dataset URLs",
)
async def get_process_version_outputs(
    process_id: str,
    version: Optional[int] = Query(
        None, description="Version number to fetch outputs for. Omit to get the latest (highest) version."
    ),
    access: ProjectReadAccess = Depends(resolve_project_for_read),
    db: AsyncSession = Depends(get_db),
):
    """Just the outputs for a single process version: {version, state, outputs}.

    'outputs' maps each output name to a /projects/{project_id}/dataset/{id} metadata URL,
    populated once the version's state is 'done'.

    'version' is optional — omit it for the latest version. Returns 404 if the process or
    the requested version is not found.

    IMPORTANT: the URLs here are dataset METADATA URLs, NOT directly usable as input_data
    for create_process. To get the actual file URL, extract the dataset id (the last path
    segment) and call get_dataset, then use the 'url' field from that response.
    """
    pv = await _load_process_version(db, access.project.id, process_id, version)
    # Free the pooled connection before serialize+send (see docs/plans/done/db-pool-commit-before-k8s-io.md).
    await db.commit()
    return redact_project_id({
        "version": pv.version,
        "state": pv.state.value,
        "outputs": pv.build_outputs(access.project.id),
    }, access)


@router.get("/projects/{project_id}/process/{process_id}/logs", operation_id="get_process_logs", summary="Get job execution logs")
async def get_process_logs(
    process_id: str,
    version: Optional[int] = None,
    offset: int = Query(0, description="Log entry offset. Positive = from the start; negative = from the end (e.g. -50 gives the last 50 lines)."),
    limit: Optional[int] = Query(None, description="Maximum number of log entries to return. Omit for all entries from offset."),
    access: ProjectReadAccess = Depends(resolve_project_for_read),
    db: AsyncSession = Depends(get_db)
):
    """Retrieve execution logs for a process job, optionally filtered to a specific version.

    Use this to diagnose why a job failed (state == 'failed'). Log entries
    include timestamps and messages.

    Always pass 'version' when diagnosing a specific run — omitting it returns
    logs from ALL versions interleaved.

    Pagination examples:
    - offset=0, limit=100   → first 100 lines
    - offset=100, limit=100 → next 100 lines
    - offset=-50            → last 50 lines (tail)
    - offset=-100, limit=50 → 50 lines starting 100 from the end
    """
    process_stmt = select(Process).where(Process.id == process_id)
    process_result = await db.execute(process_stmt)
    process = process_result.scalar_one_or_none()
    if not process or process.project_id != access.project.id:
        raise HTTPException(status_code=404, detail="Process not found")

    base = select(ProcessLog).where(ProcessLog.process_id == process_id)
    if version is not None:
        base = base.where(ProcessLog.version == version)

    actual_offset = offset
    if offset < 0:
        count_q = select(func.count()).select_from(
            base.order_by(None).subquery()
        )
        total = (await db.execute(count_q)).scalar()
        actual_offset = max(0, total + offset)

    stmt = base.order_by(ProcessLog.timestamp).offset(actual_offset)
    if limit is not None:
        stmt = stmt.limit(limit)

    result = await db.execute(stmt)
    logs = result.scalars().all()
    # Free the pooled connection before serialize+send (see docs/plans/done/db-pool-commit-before-k8s-io.md).
    await db.commit()
    return [log.to_dict() for log in logs]


class CloneRequest(BaseModel):
    parameter_overrides: Optional[Dict[str, Any]] = Field(None, description="Keys to change relative to the source version. All other parameters are copied unchanged.")
    resource_requests: Optional[ResourceRequests] = Field(None, description="Override resource limits for the cloned run. IMPORTANT: always set this for inversions — the source version may have used the small defaults (1 CPU, 2Gi RAM) which are insufficient. Reason about your dataset size and set cpu and memory accordingly before submitting.")
    deadline_seconds: Optional[int] = Field(None, description="Override the deadline (seconds) for the cloned run. IMPORTANT: inversions routinely run for hours — a job killed by deadline produces NO output. Reason about your dataset size and set this explicitly. If omitted, inherits from the source version.")
    cluster: Optional[Ref] = Field(None, description="Override the cluster for the cloned run — {id, [name]}. Obtain from available_clusters. If omitted, inherits the source version's cluster (re-validated; falls back to the first allowed cluster if that cluster is no longer allowed/active).")
    fragmentable: Optional[bool] = Field(None, description="Override the fan-out mode for the cloned run (only meaningful for x-fragmentable: 'optional' types). True = fan out per part, False = whole-dataset run. If omitted, inherits the source version's choice.")


@router.post("/projects/{project_id}/process/{process_id}/versions/{version}/clone", operation_id="clone_process_version", summary="Clone a process version with parameter overrides")
async def clone_process_version(
    process_id: str,
    version: int,
    body: Optional[CloneRequest] = None,
    project: Project = Depends(require_project_member),
    auth: AuthContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Create a new version of a process by copying parameters from an existing version with optional overrides.

    This enables the iterative tuning workflow: run a process, inspect results,
    adjust one or two parameters, and re-run — without re-specifying all parameters.

    Resource limits and deadline are inherited from the source version unless explicitly
    overridden in the request body.

    RESOURCE SIZING — if the process type is an inversion, always override resources:
    - The source version may have been created with defaults (1 CPU, 2Gi RAM, 1h deadline),
      which will cause the inversion job to be OOM-killed or hit the deadline with no output.
    - Before submitting, reason about your dataset size and the resources available in the
      environment, then set resource_requests and deadline_seconds explicitly.

    Returns the same {"id", "versions": [{"version"}]} format as create_process.
    Poll get_process(project_id, process_id) to track the new version's state.

    Example — clone version 2, change one parameter, sized for inversion:
        POST /projects/{project_id}/process/abc-123/versions/2/clone
        Body: {
          "parameter_overrides": {"regularization": 0.5},
          "resource_requests": {"cpu": "<based on data size>", "memory": "<based on data size>"},
          "deadline_seconds": <estimated runtime in seconds>
        }
    """
    stmt = select(ProcessVersion).options(
        selectinload(ProcessVersion.process)
    ).where(
        ProcessVersion.process_id == process_id,
        ProcessVersion.version == version
    )
    result = await db.execute(stmt)
    source_version = result.scalar_one_or_none()

    if not source_version:
        raise HTTPException(status_code=404, detail="Process version not found")

    process = source_version.process
    if process.project_id != project.id:
        raise HTTPException(status_code=404, detail="Process version not found")

    from backend.services.storage_service import translate_urls_in_dict
    http_params = translate_urls_in_dict(source_version.parameters, to_storage=False)
    if body and body.parameter_overrides:
        http_params.update(body.parameter_overrides)

    resource_requests = (
        body.resource_requests.model_dump(by_alias=True) if body and body.resource_requests
        else source_version.resource_requests
    )
    deadline_seconds = (
        body.deadline_seconds if body and body.deadline_seconds is not None
        else source_version.deadline_seconds
    )
    cluster_id = (
        body.cluster.id if body and body.cluster is not None
        else source_version.k8s_cluster_id
    )
    # Fan-out mode: inherit the source version's choice unless explicitly overridden.
    fragmentable = (
        body.fragmentable if body and body.fragmentable is not None
        else source_version.fragmentable
    )

    # type/environment are per-version now — clone from the SOURCE version, not the process.
    proc = {
        "id": process_id,
        "type": source_version.type,
        "environment_id": source_version.environment_id,
        "params": http_params,
        "resource_requests": resource_requests,
        "deadline_seconds": deadline_seconds,
        "fragmentable": fragmentable,
        "cluster": {"id": cluster_id} if cluster_id is not None else None
    }

    new_process, new_version = await Process.create_queued(
        db=db,
        proc=proc,
        project_id=process.project_id,
        environment_id=source_version.environment_id,
        username=auth.user.username
    )

    return {"id": new_process.id, "versions": [{"version": new_version}]}


@router.post("/projects/{project_id}/process/{process_id}/versions/{version}/cancel", operation_id="cancel_process_version", summary="Cancel a running or queued process")
async def cancel_process_version(
    process_id: str,
    version: int,
    project: Project = Depends(require_project_member),
    db: AsyncSession = Depends(get_db)
):
    """Cancel a process version that is currently queued or running.

    Deletes the Kubernetes job (if one has been submitted) and marks the version as failed.
    Has no effect and returns 409 if the version is already in a terminal state (done/failed).
    """
    stmt = select(ProcessVersion).options(
        selectinload(ProcessVersion.process),
        selectinload(ProcessVersion.batches),
    ).where(
        ProcessVersion.process_id == process_id,
        ProcessVersion.version == version
    )
    result = await db.execute(stmt)
    version_obj = result.scalar_one_or_none()

    if not version_obj:
        raise HTTPException(status_code=404, detail="Process version not found")

    process = version_obj.process
    if process.project_id != project.id:
        raise HTTPException(status_code=404, detail="Process version not found")

    from backend.models import ProcessState
    if version_obj.state not in (ProcessState.QUEUED, ProcessState.STARTING, ProcessState.RUNNING):
        raise HTTPException(status_code=409, detail=f"Process version is already in terminal state: {version_obj.state.value}")

    # Cancel every batch's Job (one batch in this plan; the loop generalises to the P batches of
    # plan 04). Linked/attached fragments own no Job and need no teardown.
    batch_jobs = [b.k8s_job_name for b in version_obj.batches if b.k8s_job_name]
    if batch_jobs:
        from backend.services.k8s_client import k8s_clients
        from backend.models.cluster import get_cluster_for_process_version
        try:
            cluster = await get_cluster_for_process_version(db, version_obj)
            kc = k8s_clients.get(cluster)
            for job_name in batch_jobs:
                # Hard-kill the running pod (grace period 0) so it stops consuming
                # CPU/memory immediately rather than draining slowly.
                pod = await kc.get_pod_for_job(job_name)
                if pod:
                    await kc.delete_pod(pod.metadata.name, grace_period_seconds=0)
                # Delete the job with cascade propagation so the pod and the Kueue
                # Workload (which holds the queue quota) are garbage-collected instead
                # of being orphaned and blocking the next version's admission.
                await kc.delete_job(job_name)
        except Exception as e:
            # Best-effort cleanup — the version is still marked FAILED below even if the
            # cluster is unreachable (e.g. retired/torn down), but surface the failure
            # instead of silently swallowing it (see CLAUDE.md "Never swallow errors").
            logger.warning(f"Could not delete K8s job(s) {batch_jobs} on cancel: {e}")
            await version_obj.add_log_entry(db, f"WARNING: Could not delete cluster job (cluster may be unreachable): {e}")

    await version_obj.add_log_entry(db, "Process cancelled by user")
    await version_obj.record_state(db, ProcessState.FAILED, process.project_id)

    return {"status": "cancelled"}


class PositionUpdate(BaseModel):
    x: float
    y: float


@router.patch("/projects/{project_id}/process/{process_id}/position", operation_id="update_process_position", status_code=204, summary="Save FlowView node position")
async def update_process_position(
    process_id: str,
    body: PositionUpdate,
    project: Project = Depends(require_project_member),
    db: AsyncSession = Depends(get_db)
):
    """Persist the FlowView canvas position for a process node."""
    stmt = select(Process).where(Process.id == process_id)
    result = await db.execute(stmt)
    process = result.scalar_one_or_none()

    if not process or process.project_id != project.id:
        raise HTTPException(status_code=404, detail="Process not found")

    process.flow_x = body.x
    process.flow_y = body.y
    await db.commit()


@router.websocket("/ws/process/{process_id}/logs")
async def process_logs_websocket(websocket: WebSocket, process_id: str, version: Optional[int] = None):
    """WebSocket endpoint for streaming process logs.

    Authenticated via first-message auth: the client accepts the socket, then must send
    {"token": "<bearer token>"} as its first message. The token is validated and the caller
    must be a REAL member of the process's project. Unlike the state socket (whose body is
    stripped to a bare refetch signal), the log lines ARE the payload here, so the socket
    needs real auth rather than a slimmed body. See docs/plans/done/ws-data-leak-fixes.md.
    """
    from backend.database import async_session_maker

    await websocket.accept()

    # First-message auth: the token travels in the first client message, never in the URL
    # (query params leak into proxy logs / browser history) or an Authorization header
    # (browsers can't set one on `new WebSocket()`). The wait_for timeout stops a client that
    # never authenticates from holding the socket open forever.
    try:
        raw = await asyncio.wait_for(websocket.receive_text(), timeout=10)
    except (asyncio.TimeoutError, WebSocketDisconnect):
        await websocket.close(code=1008)
        return

    try:
        token = json.loads(raw).get("token")
    except (ValueError, TypeError, AttributeError):
        token = None

    async with async_session_maker() as db:
        auth = await authenticate_token(token, db) if token else None
        project_id = None
        if auth is not None:
            project_id = (await db.execute(
                select(Process.project_id).where(Process.id == process_id)
            )).scalar_one_or_none()
        if auth is None or project_id is None or not await _is_project_member(db, project_id, auth):
            await websocket.close(code=1008)
            return

    await ws_manager.connect_logs(process_id, websocket)

    try:
        async with async_session_maker() as db:
            stmt = select(ProcessLog).where(ProcessLog.process_id == process_id)
            if version is not None:
                stmt = stmt.where(ProcessLog.version == version)
            stmt = stmt.order_by(ProcessLog.timestamp)

            result = await db.execute(stmt)
            logs = result.scalars().all()

            # End the read transaction before streaming the historical dump to the socket so the
            # pooled connection isn't held across the send loop. The logs are already materialized
            # and stay readable after commit() under expire_on_commit=False. See
            # docs/plans/done/db-pool-commit-before-k8s-io.md.
            await db.commit()

            for log in logs:
                await websocket.send_json(log.to_dict())

        while True:
            await websocket.receive_text()

    except WebSocketDisconnect:
        await ws_manager.disconnect_logs(process_id, websocket)
    except Exception:
        await ws_manager.disconnect_logs(process_id, websocket)


@router.websocket("/ws/processes/updates")
async def process_state_websocket(websocket: WebSocket):
    """WebSocket endpoint for streaming global process state updates"""
    await websocket.accept()
    await ws_manager.connect_state(websocket)

    try:
        await websocket.send_json({"refetch": True})

        while True:
            await websocket.receive_text()

    except WebSocketDisconnect:
        await ws_manager.disconnect_state(websocket)
    except Exception:
        await ws_manager.disconnect_state(websocket)
