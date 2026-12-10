from sqlalchemy import Column, String, DateTime, JSON, Integer, ForeignKey, Enum, Index, UniqueConstraint, Text, select, update, Table, Float, Boolean
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import relationship, selectinload
from datetime import datetime, timedelta
from typing import Dict, Any, Optional
import uuid
import enum
import asyncio
import re

from backend.database import Base


def _iso8601_duration(delta: timedelta) -> str:
    """Format a timedelta as an ISO 8601 duration string (e.g. 'PT1H3M42S').

    Fractional seconds are preserved. Negative durations are not expected
    (completed_at should never precede started_at) but are represented with a
    leading '-' on the whole duration if they occur.
    """
    total = delta.total_seconds()
    sign = "-" if total < 0 else ""
    total = abs(total)
    hours, rem = divmod(total, 3600)
    minutes, seconds = divmod(rem, 60)
    parts = []
    if hours:
        parts.append(f"{int(hours)}H")
    if minutes:
        parts.append(f"{int(minutes)}M")
    # Always emit seconds so a zero-length duration renders as 'PT0S'.
    if seconds or not parts:
        # Drop trailing ".0" for whole-second durations, keep fractions otherwise.
        parts.append(f"{seconds:g}S")
    return f"{sign}PT{''.join(parts)}"


# The first `/datasets/{id}/` dir prefix of a URL (non-greedy, so a part file such as
# `.../datasets/{id}/parts/{slug}/data.msgpack` still derives the dataset-root manifest, not a
# nested dir). Group 1 is the prefix up to and including that trailing slash.
_DATASET_DIR_RE = re.compile(r"^(.*?/datasets/[^/]+/)")


def _is_dataset_url(value) -> bool:
    """Whether a parameter value is any file URL under a `/datasets/{id}/` dir.

    Broader than `_is_info_json_url`: matches the `info.json` manifest, a `root.msgpack`
    root file (the legacy committed form), and per-part files alike — any
    `<scheme>://.../datasets/{id}/...` or HTTP `/files/.../datasets/{id}/...` URL. The
    coordinator keys on this (not on "ends in info.json") so a legacy root-file param is
    resolved/narrowed via its sibling manifest instead of riding through un-narrowed. See
    docs/plans/parallelization/10-dataset-param-canonical-form.md §3.
    """
    return isinstance(value, str) and bool(_DATASET_DIR_RE.match(value))


def _derive_manifest_url(value: str) -> str:
    """The `.../datasets/{id}/info.json` manifest URL for any dataset file URL.

    Same split logic as `Dataset._derive_info_url`, but keyed off the URL alone (the id is
    read from the path, not a Dataset row): for an `info.json` value it is idempotent; for a
    `root.msgpack`/part value it yields the sibling manifest.
    """
    return _DATASET_DIR_RE.match(value).group(1) + "info.json"


def _is_info_json_url(value) -> bool:
    """Whether a parameter value is a dataset `info.json` manifest reference.

    A dataset input is referenced by its `info.json` URL (see
    docs/plans/parallelization/architecture/rootless-datasets.md "The url field").
    Matched here on both HTTP `/files/.../datasets/{id}/info.json` and the storage
    `<scheme>://.../datasets/{id}/info.json` form (run_task narrows on the storage
    params), i.e. any URL under a `/datasets/{id}/` dir whose leaf is `info.json`.
    """
    return (isinstance(value, str)
            and "/datasets/" in value
            and value.rstrip("/").endswith("/info.json"))


def _collect_info_json_urls(obj, found=None) -> set:
    """Every distinct dataset `info.json` URL appearing anywhere in `obj`."""
    if found is None:
        found = set()
    if _is_info_json_url(obj):
        found.add(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            _collect_info_json_urls(v, found)
    elif isinstance(obj, list):
        for v in obj:
            _collect_info_json_urls(v, found)
    return found


def _collect_manifest_urls(obj, found=None) -> set:
    """Every distinct derived `info.json` manifest URL for the dataset file URLs in `obj`.

    Unlike `_collect_info_json_urls` this matches ANY `/datasets/{id}/` file (info.json,
    root.msgpack, or part) and collects its derived manifest URL — so a legacy root-file
    param is read as a manifest and fans out correctly. Deduped by derived URL, so two params
    pointing at different files of the same dataset trigger a single manifest read.
    """
    if found is None:
        found = set()
    if _is_dataset_url(obj):
        found.add(_derive_manifest_url(obj))
    elif isinstance(obj, dict):
        for v in obj.values():
            _collect_manifest_urls(v, found)
    elif isinstance(obj, list):
        for v in obj:
            _collect_manifest_urls(v, found)
    return found


def _narrow_params(obj, manifests: dict, slug: str):
    """A deep copy of `obj` with each dataset URL replaced by that part's primary data-file
    URL (or None if the input has no part by that name).

    `manifests` maps derived info.json URL → its parsed manifest. The substituted value is
    the part's msgpack (the manifest's top-level `mime_type` key of the part's `files` map);
    an absent part narrows to None — "this input has no part by this name" — which a
    fragmentable process treats as an empty input for that part (see reuse.md "fragment
    universe", decision 5). Keyed on `_is_dataset_url` (not just info.json), so a legacy
    `root.msgpack` param narrows via its sibling manifest exactly like an info.json one.
    """
    if _is_dataset_url(obj):
        manifest = manifests[_derive_manifest_url(obj)]
        part = (manifest.get("parts") or {}).get(slug)
        if not part:
            return None
        return (part.get("files") or {}).get(manifest.get("mime_type"))
    if isinstance(obj, dict):
        return {k: _narrow_params(v, manifests, slug) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_narrow_params(v, manifests, slug) for v in obj]
    return obj


def _resolve_root_params(obj, manifests: dict):
    """A deep copy of `obj` with each dataset `info.json` URL resolved to its root data-file
    URL (`manifest["files"][mime_type]` = `root.msgpack`), for a NON-fan-out launch.

    `run()` always wants a `.msgpack`, never an info.json (plan 10 "the key observation"):

    - An `info.json` value is resolved to its root file via `manifests` (keyed by the derived
      manifest URL, which for an info.json value is itself). A **rootless** dataset (no entry
      for `mime_type` under `files`) raises — you cannot hand a rootless dataset whole to a
      non-fragmenting `run()` (plan 10 §4); failing loud beats an un-openable reference that
      fails obscurely downstream.
    - A data-file dataset value (legacy `root.msgpack` / a part) passes through verbatim — it
      is already openable, so this incurs no manifest read (plan 10 §3 optimisation; callers
      only read manifests for the info.json values actually present).
    """
    if _is_dataset_url(obj):
        if not _is_info_json_url(obj):
            return obj  # already a data file — openable as-is, no resolution needed
        manifest = manifests[_derive_manifest_url(obj)]
        root = (manifest.get("files") or {}).get(manifest.get("mime_type"))
        if root is None:
            raise ValueError(
                f"Dataset {obj} is rootless (no root data file) and cannot be passed whole to a "
                f"non-fan-out run; re-run this version fragmentable (fan out per part) instead.")
        return root
    if isinstance(obj, dict):
        return {k: _resolve_root_params(v, manifests) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_root_params(v, manifests) for v in obj]
    return obj


def _should_fan_out(cap, fragmentable: bool) -> bool:
    """Decide whether a version fans out, from its type capability + the resolved per-run
    `fragmentable` flag (docs/plans/parallelization-fanout-mode.md §4).

    `cap` is the process type's `x-fragmentable` capability declaration (normalized values):

    - **always** → ALWAYS fans out (one run per input part); no per-run choice.
    - **optional** → the resolved per-run `fragmentable` boolean decides.
    - **never / absent** (anything else, incl. stale pre-rename values) → NEVER fans out.

    The decision is domain-blind: it is a pure function of the generic capability and the
    generic flag, with no reference to input shape or any process concept (§4a). `fragmentable`
    is the value already resolved against the type's `x-fragmentable-default` by the caller
    (`_fanout_fragments`).
    """
    if cap == "always":
        return True
    if cap == "optional":
        return bool(fragmentable)
    return False


def _canonical_task_doc(process_type: str, env_pin: str, narrowed_params) -> dict:
    """The per-fragment process-spec document whose hash is the fragment's content key.

    It folds in exactly the determinants of a fragment's output (fragment-store.md "The
    fragment key"):

    - ``process_type`` and ``environment`` — the code. ``env_pin`` is the environment's
      immutable image reference (``docker_image``): a new build ⇒ a new image ⇒ a new
      key, so a bug-fix re-run with unchanged inputs re-keys rather than serving a stale
      result.
    - ``parameters`` — the NARROWED params: the version-level non-fragment params
      (scalars/config — a common prefix across the version's fragments, so changing one
      re-keys every fragment) plus this fragment's input part URL(s). Because files are
      referenced by content-addressed URL (write-once ⇒ same URL ⟺ same bytes), hashing
      the params captures input-content identity for free; an absent/empty part narrows to
      ``null``, so present-vs-absent is a change.

    Resource requests (cpu/memory/parallelism/deadline) are DELIBERATELY ABSENT — they are
    not part of this document (they live on ProcessVersion.resource_requests), so
    "re-run with more memory" resolves to the SAME key and retries in place (§4).
    """
    return {"process_type": process_type, "environment": env_pin, "parameters": narrowed_params}


def _canonical_task_json(process_type: str, env_pin: str, narrowed_params) -> str:
    """The canonical serialization of the per-fragment spec document (sorted keys, no
    insignificant whitespace, UTF-8). These exact bytes are both hashed into the content
    key AND written to ``fragments/{hash}/task.json``, so ``hash(task.json) == {hash}``.
    """
    import json as _json
    doc = _canonical_task_doc(process_type, env_pin, narrowed_params)
    return _json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _content_key(process_type: str, env_pin: str, narrowed_params) -> str:
    """The content key: SHA-256 hex of the canonical per-fragment spec document.

    Canonical serialization so logically-equal specs hash equal (fragment-store.md "The
    fragment key").
    """
    import hashlib
    canonical = _canonical_task_json(process_type, env_pin, narrowed_params)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ProcessState(str, enum.Enum):
    QUEUED = "queued"
    STARTING = "starting"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class ProcessTag(Base):
    __tablename__ = "process_tags"

    id = Column(String(255), primary_key=True, default=lambda: str(uuid.uuid4()))
    project_id = Column(String(255), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(100), nullable=False)
    color = Column(String(32), nullable=False, default="#6c757d")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    def to_dict(self):
        return {"id": self.id, "name": self.name, "color": self.color}


process_version_tags_table = Table(
    "process_version_tags",
    Base.metadata,
    Column("process_version_id", Integer, ForeignKey("process_versions.id", ondelete="CASCADE"), primary_key=True),
    Column("tag_id", String(255), ForeignKey("process_tags.id", ondelete="CASCADE"), primary_key=True),
    Column("added_at", DateTime, nullable=False),
    Column("added_by", String(255), nullable=False, default=""),
)


class Process(Base):
    __tablename__ = "processes"

    id = Column(String(255), primary_key=True, default=lambda: str(uuid.uuid4()))
    name = Column(String(255), nullable=False)
    # NOTE: `type` and `environment_id` are per-run and live on ProcessVersion, not here —
    # every version records the process type and environment it actually ran under. See
    # docs/plans/done/move-type-environment-to-processversion.md.
    project_id = Column(String(255), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    flow_x = Column(Float, nullable=True)
    flow_y = Column(Float, nullable=True)
    # Attribution for the admin stats dashboard (docs/plans/admin-stats-dashboard.md); nullable,
    # SET NULL — see Project.created_by.
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)

    # Relationships
    project = relationship("Project", back_populates="processes")
    created_by_user = relationship("User", foreign_keys=[created_by])
    versions = relationship("ProcessVersion", back_populates="process", cascade="all, delete-orphan", order_by="ProcessVersion.version")
    logs = relationship("ProcessLog", back_populates="process", cascade="all, delete-orphan")

    def to_dict(self, verbose: bool = False, include_versions: bool = False):
        """Convert to API response format.

        `verbose` controls caller-aware verbosity (see docs/plans/done/
        mcp-terse-process-tools.md):

        - verbose=True (frontend, ?verbose=true) — the full payload: every version
          serialized with full parameters/outputs/etc. This reproduces the historical
          shape exactly.
        - verbose=False (MCP/terse, the default):
            - include_versions=False (list_processes rows): a single short row per
              process — {id, name, type, latest_version, latest_state, n_versions}.
            - include_versions=True (get_process overview): the process plus its
              version-summary rows — {id, name, type, latest_version, latest_state,
              versions: [version rows]} (no parameters).

        `type`/`latest_state` are per-version fields read from the latest (highest)
        version, since type/environment moved off Process onto ProcessVersion.
        """
        sorted_versions = sorted(self.versions, key=lambda x: x.version)

        if verbose:
            return {
                "id": self.id,
                "name": self.name,
                # `type` and `environment` are per-version — read them from a version entry
                # (typically versions[-1] for the "current" type/environment).
                "project_id": self.project_id,
                "flow_x": self.flow_x,
                "flow_y": self.flow_y,
                "versions": [v.to_dict(self.project_id, verbose=True) for v in sorted_versions]
            }

        latest = sorted_versions[-1] if sorted_versions else None
        result = {
            "id": self.id,
            "name": self.name,
            "type": latest.type if latest else None,
            "latest_version": latest.version if latest else None,
            "latest_state": latest.state.value if latest else None,
        }
        if include_versions:
            result["versions"] = [v.to_dict(self.project_id, verbose=False) for v in sorted_versions]
        else:
            result["n_versions"] = len(sorted_versions)
        return result

    @staticmethod
    def extract_dependencies(params: Dict[str, Any]) -> list:
        """Extract dataset URLs from params and build dependency list"""
        dependencies = []

        def find_dataset_urls(obj, path=""):
            """Recursively find dataset URLs in nested structures"""
            if isinstance(obj, str):
                # A dataset param's current form is a FILE URL (/files/.../datasets/{id}/...). The
                # reference-URL form (/projects/{project_id}/dataset/{id}) is backwards-compat for
                # params persisted before the 137e8c3 storage-URL refactor — not a role
                # distinction; both are matched here so old projects keep resolving dependencies.
                import re
                from backend.config import settings
                dataset_url_pattern = re.compile(
                    rf"^{re.escape(settings.backend_base_url)}/projects/[^/]+/dataset/([^/]+)$"
                )
                files_url_prefix = f"{settings.backend_base_url}/files/"

                dataset_url_match = dataset_url_pattern.match(obj)
                if dataset_url_match:
                    # Reference URL (legacy persisted param): extract dataset_id from URL
                    dataset_id = dataset_url_match.group(1)
                    dependencies.append({
                        "source_dataset_id": dataset_id,
                        "target_param_name": path
                    })
                elif obj.startswith(files_url_prefix) and "/datasets/" in obj:
                    # File URL (current form): extract dataset_id from path
                    import re
                    match = re.search(r'/datasets/([^/]+)/', obj)
                    if match:
                        dataset_id = match.group(1)
                        dependencies.append({
                            "source_dataset_id": dataset_id,
                            "target_param_name": path
                        })
            elif isinstance(obj, dict):
                for key, value in obj.items():
                    new_path = f"{path}.{key}" if path else key
                    find_dataset_urls(value, new_path)
            elif isinstance(obj, list):
                for i, item in enumerate(obj):
                    new_path = f"{path}[{i}]"
                    find_dataset_urls(item, new_path)

        find_dataset_urls(params)
        return dependencies

    @classmethod
    async def create_queued(
        cls,
        db: AsyncSession,
        proc: Dict[str, Any],
        project_id: str,
        environment_id: str,
        username: str
    ) -> tuple:
        """
        Quickly create a process in QUEUED state and schedule background execution.

        Validates user existence, creates DB records, and returns immediately.
        Balance checking, dependency resolution, and K8s job submission happen
        in the background via run_task(). On any failure there, state becomes FAILED.

        Returns:
            Tuple of (Process, version_number)
        """
        from backend.models import User
        from backend.services.storage_service import translate_urls_in_dict, get_storage_base_url
        from fastapi import HTTPException

        # Validate user exists (only existence check — balance checked in background)
        stmt = select(User).where(User.username == username)
        result = await db.execute(stmt)
        user = result.scalar_one_or_none()

        if not user:
            raise HTTPException(status_code=401, detail="User not found")

        # Check if this is a new version of an existing process
        existing_id = proc.get("id")
        process = None

        if existing_id:
            stmt = select(Process).options(selectinload(Process.versions)).where(Process.id == existing_id)
            result = await db.execute(stmt)
            process = result.scalar_one_or_none()

        if process:
            new_version = len(process.versions) + 1
        else:
            process = Process(
                id=str(uuid.uuid4()),
                name=proc.get("name", f"{proc['type']}-process"),
                project_id=project_id,
                # Attribution for the admin stats dashboard — the acting user is loaded above.
                created_by=user.id,
            )
            db.add(process)
            new_version = 1

        # Translate HTTP URLs to storage URLs. The scheme must match the project's own storage
        # backend (s3 for MinIO, gs for GCS, …) so the pod opens the right fsspec filesystem — see
        # docs/plans/per-project-storage-routing.md.
        params = proc.get("params", {})
        storage_base = await get_storage_base_url(db, project_id)
        params = translate_urls_in_dict(params, to_storage=True, scheme=storage_base.split("://", 1)[0])

        resource_requests = proc.get("resource_requests", {
            "cpu": "1000m",
            "memory": "2Gi",
            "ephemeral-storage": "10Gi"
        })
        deadline_seconds = proc.get("deadline_seconds", 3600)

        # --- Validate parallelism (P) ---
        # P rides inside resource_requests (a user-set knob alongside cpu/memory), defaults to 1,
        # and must be a positive integer — validated like the other resource requests. It is a
        # pure concurrency ceiling (how many pods the runnable fragments spread across); it does
        # NOT affect pod size, so the single-node-capacity check below (cpu/memory vs one node) is
        # unchanged. See docs/plans/parallelization/04-parallelism-batching.md.
        parallelism = resource_requests.get("parallelism", 1)
        if isinstance(parallelism, bool) or not isinstance(parallelism, int) or parallelism < 1:
            raise HTTPException(status_code=400, detail="parallelism must be a positive integer")

        # --- Resolve and validate the requested cluster ---
        # Re-derives the allowed set and limits server-side rather than trusting the
        # submitted cluster/resource_requests — the client already enforced the same
        # limits via sliders bounded by GET /projects/{project_id}/utilities/available-clusters.
        from backend.models.cluster import get_allowed_clusters
        from backend.services.k8s_client import k8s_clients, _parse_cpu_cores, _parse_memory_gb
        from backend.services.cluster_providers import get_cluster_provider

        allowed = await get_allowed_clusters(db, user, project_id, resource_requests)
        if not allowed:
            raise HTTPException(status_code=400, detail="No clusters available to run this process.")

        cluster_ref = proc.get("cluster")
        cluster_id = cluster_ref["id"] if cluster_ref else None
        if cluster_id is None:
            cluster = allowed[0]  # first by sort_order — MCP/script clients that omit cluster_id
        else:
            cluster = next((c for c in allowed if c.id == cluster_id), None)
            if cluster is None:
                raise HTTPException(status_code=400, detail=f"Cluster {cluster_id} is not allowed for this request.")

        # A pod is atomic — it must fit on one node — so the ceiling that actually bounds a task is
        # the cluster's single-node capacity, NOT the cluster-wide Kueue aggregate. Validating
        # against node_capacity() rejects an unschedulable task at submit instead of admitting it
        # on aggregate quota and letting its pod hang Unschedulable until its deadline burns. No
        # fallback: a provider that can't report capacity raises (a real misconfiguration to fix,
        # not a guessed ceiling). See docs/plans/done/single-node-task-size-accounting.md.
        provider = get_cluster_provider(cluster.cluster_type)
        limits = await provider.node_capacity(k8s_clients.get(cluster), cluster.provider_config)

        requested_cpu = _parse_cpu_cores(resource_requests.get("cpu", "1000m"))
        requested_memory = _parse_memory_gb(resource_requests.get("memory", "2Gi"))
        if requested_cpu > limits["max_cpu_cores"]:
            raise HTTPException(status_code=400, detail=f"Requested CPU ({requested_cpu} cores) exceeds single-node capacity ({limits['max_cpu_cores']} cores)")
        if requested_memory > limits["max_memory_gb"]:
            raise HTTPException(status_code=400, detail=f"Requested memory ({requested_memory} GB) exceeds single-node capacity ({limits['max_memory_gb']} GB)")
        if cluster.max_runtime_seconds is not None and deadline_seconds > cluster.max_runtime_seconds:
            raise HTTPException(status_code=400, detail=f"Requested deadline ({deadline_seconds}s) exceeds cluster limit ({cluster.max_runtime_seconds}s)")

        version_obj = ProcessVersion(
            process_id=process.id,
            version=new_version,
            # type and environment are per-run — recorded on the version, never mutated on the
            # process (so history stays truthful and an in-flight version keeps its own image).
            type=proc["type"],
            environment_id=environment_id,
            parameters=params,
            state=ProcessState.QUEUED,
            dependencies=[],  # Resolved in background
            resource_requests=resource_requests,
            deadline_seconds=deadline_seconds,
            # Per-run fan-out mode (nullable): what the caller chose, or None to defer to the
            # type's x-fragmentable-default (resolved at fan-out). A sibling of resource_requests,
            # never a parameter — see docs/plans/parallelization-fanout-mode.md §3.
            fragmentable=proc.get("fragmentable"),
            k8s_cluster_id=cluster.id,
            # Attribution for the admin stats dashboard — every version records its submitter.
            created_by=user.id,
        )
        # The single root fragment (1:1:1). It exists from creation so the version's state is
        # always a roll-up of real fragments, and an early failure in run_task (before any Batch
        # is launched) has a fragment to mark FAILED. The Batch is created later, in run_task, when
        # the Job is submitted — log_retrieval_state et al. now live on the Batch, not here.
        version_obj.fragments = [VersionFragment(part_path="root", state=ProcessState.QUEUED)]
        db.add(version_obj)

        await db.commit()

        # Broadcast a bare refetch signal to connected clients. The payload carries no
        # process/project ids or output URLs — the sole frontend consumer ignores the body
        # and just refetches through the access-checked REST endpoints. See
        # docs/plans/done/ws-data-leak-fixes.md.
        from backend.services.websocket_service import ws_manager
        await ws_manager.broadcast_state({"refetch": True})

        # Schedule background task — balance check, dependency resolution, K8s submission
        asyncio.create_task(version_obj.run_task(username))

        return process, new_version


class ProcessVersion(Base):
    __tablename__ = "process_versions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    process_id = Column(String(255), ForeignKey("processes.id", ondelete="CASCADE"), nullable=False, index=True)
    version = Column(Integer, nullable=False)
    # Per-run process type + environment (moved off Process — see
    # docs/plans/done/move-type-environment-to-processversion.md). environment_id is RESTRICT:
    # an environment referenced by any historical version cannot be deleted.
    type = Column(String(100), nullable=False)
    environment_id = Column(String(255), ForeignKey("environments.id", ondelete="RESTRICT"), nullable=False, index=True)
    parameters = Column(JSON, nullable=False)  # Process parameters
    state = Column(Enum(ProcessState), default=ProcessState.QUEUED, nullable=False, index=True)
    dependencies = Column(JSON, default=list, nullable=False)  # Array of dependency objects
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)
    # Attribution for the admin stats dashboard (docs/plans/admin-stats-dashboard.md); nullable,
    # SET NULL — see Project.created_by.
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)

    # Requested-run fields — these describe the run the user asked for, so they stay on the
    # version (see docs/plans/parallelization/01... "Resource requests — CONFIRMED: on
    # ProcessVersion"). The per-run EXECUTION fields (k8s_job_name/namespace, started_at/
    # completed_at, refresh_token_hash, last_monitored_at and the log_* tracking) moved onto
    # Batch — one Batch is one pod/Job, and those fields are per-pod.
    resource_requests = Column(JSON, default=lambda: {"cpu": "1000m", "memory": "2Gi", "ephemeral-storage": "10Gi"}, nullable=True)
    deadline_seconds = Column(Integer, default=3600, nullable=True)  # 1 hour default
    # Per-run fan-out mode for an `x-fragmentable: optional` process type
    # (docs/plans/parallelization-fanout-mode.md §3). A sibling of resource_requests, NOT
    # a parameter — so it is excluded from the content-key document, exactly like
    # resource_requests. Nullable: True = fan out per part, False = one whole-dataset run,
    # NULL = use the type's `x-fragmentable-default` (resolved in _fanout_fragments). Ignored
    # for `always`/`never`/absent capabilities (they have no per-run choice).
    fragmentable = Column(Boolean, nullable=True)
    # Which Cluster this version's batch(es) run on. Chosen + validated at submit time, before any
    # Batch exists (Process.create_queued), so it is a requested-run property kept on the version —
    # the Batch resolves its cluster from here via get_cluster_for_process_version(). NULL on rows
    # created before multi-cluster support — resolved to the bootstrap default cluster.
    k8s_cluster_id = Column(String(36), ForeignKey("clusters.id"), nullable=True)

    # Relationships
    process = relationship("Process", back_populates="versions")
    # Execution model (docs/plans/parallelization): a version is realised as one or more
    # VersionFragments (unit of identity) grouped into one or more Batches (unit of execution =
    # one k8s Job/pod). In this plan it is always the degenerate 1:1:1 case — one root fragment in
    # one batch. ProcessVersion.state is a DERIVED roll-up of its fragments (see update_state).
    fragments = relationship("VersionFragment", back_populates="version", cascade="all, delete-orphan")
    batches = relationship("Batch", back_populates="version", cascade="all, delete-orphan")
    environment = relationship("Environment", back_populates="process_versions", foreign_keys=[environment_id])
    created_by_user = relationship("User", foreign_keys=[created_by])
    datasets = relationship("Dataset", back_populates="process_version")
    tags = relationship("ProcessTag", secondary=process_version_tags_table, viewonly=True)
    # viewonly=True: nothing should mutate cluster assignment through this relationship —
    # k8s_cluster_id stays the column that's actually written.
    cluster = relationship("Cluster", foreign_keys=[k8s_cluster_id], viewonly=True)

    # Tag history (append-only log of tag additions/removals, stored by name+color)
    tags_history = Column(JSON, default=list, nullable=True)

    # Constraints
    __table_args__ = (
        UniqueConstraint('process_id', 'version', name='uq_process_version'),
    )

    def build_outputs(self, project_id: str) -> dict:
        """Build the {output_name: /projects/{id}/dataset/{id} URL} map for this version.

        The values are REFERENCE URLs (pointing at a dataset row), never file URLs: the
        outputs map is always a reference URL. This is the sole producer of that role, so
        every outputs-map consumer can resolve the id by the last path segment.

        Factored out of to_dict so the terse get_process_version_outputs endpoint can
        reuse it. Requires self.datasets to be eagerly loaded.
        """
        from backend.config import settings
        return {
            dataset.dataset_name: f"{settings.backend_base_url}/projects/{project_id}/dataset/{dataset.id}"
            for dataset in self.datasets
        }

    def to_dict(self, project_id: str, verbose: bool = False):
        """Convert to API response format.

        `verbose` controls caller-aware verbosity (see docs/plans/done/
        mcp-terse-process-tools.md):

        - verbose=True (frontend) — the full version dict (unchanged historical shape).
          Requires self.datasets, self.tags, self.cluster, self.environment, and self.batches to
          be eagerly loaded. Use selectinload(ProcessVersion.datasets),
          selectinload(ProcessVersion.tags), selectinload(ProcessVersion.cluster),
          selectinload(ProcessVersion.environment), and selectinload(ProcessVersion.batches).
        - verbose=False (MCP/terse, the default) — a short version-summary row:
          {version, type, state, started_at, completed_at, run_length, has_outputs}.
          No parameters/outputs/dependencies/resource_requests/environment/cluster/tags.
          Requires self.datasets (for has_outputs) and self.batches (for the billing clock).

        Logs are never included — use GET /projects/{project_id}/process/{id}/logs.

        project_id must be passed explicitly (rather than read off self.process) to avoid
        a lazy-load on the process backref, which isn't populated by selectinload(Process.versions)
        and would raise a MissingGreenlet error in async context.
        """
        # started_at/completed_at (the billing clock) live on the batch. A version now owns up to
        # P batches (plan 04), so its run span is the UNION across them: started_at = the earliest
        # pod start, completed_at = the latest pod completion — but reported as complete only once
        # no still-running batch remains (a batch that never started a pod has no clock and does
        # not block completion). run_length is the whole-run wall-clock span. Requires self.batches
        # eagerly loaded. With a single batch this is exactly that batch's span (≡ plan 03).
        started = [b.started_at for b in self.batches if b.started_at]
        completed = [b.completed_at for b in self.batches if b.completed_at]
        started_at = min(started) if started else None
        all_batches_settled = bool(self.batches) and all(
            (b.completed_at is not None) or (b.started_at is None) for b in self.batches)
        completed_at = max(completed) if (completed and all_batches_settled) else None
        run_length = None
        if started_at is not None and completed_at is not None:
            run_length = _iso8601_duration(completed_at - started_at)

        if not verbose:
            return {
                "version": self.version,
                "type": self.type,
                "state": self.state.value,
                "started_at": started_at.isoformat() if started_at else None,
                "completed_at": completed_at.isoformat() if completed_at else None,
                "run_length": run_length,
                "has_outputs": bool(self.datasets),
                "tags": [t.to_dict() for t in self.tags],
            }

        from backend.services.storage_service import translate_urls_in_dict

        parameters = translate_urls_in_dict(self.parameters, to_storage=False)
        outputs = self.build_outputs(project_id)

        return {
            "version": self.version,
            "type": self.type,
            # minimal=True: only id/name are consumed by the frontend — not worth shipping
            # docker_image/process_id/process_types on every version. Requires
            # selectinload(ProcessVersion.environment).
            "environment": self.environment.to_dict(minimal=True) if self.environment else None,
            "parameters": parameters,
            "outputs": outputs,
            "state": self.state.value,
            "dependencies": self.dependencies,
            "resource_requests": self.resource_requests,
            "deadline_seconds": self.deadline_seconds,
            # Per-run fan-out mode (nullable bool); a sibling of resource_requests, not a
            # parameter — docs/plans/parallelization-fanout-mode.md §3.
            "fragmentable": self.fragmentable,
            "cluster": self.cluster.to_dict() if self.cluster else None,
            "tags": [t.to_dict() for t in self.tags],
            # created_at drives the client's incremental-refetch watermark
            # (docs/plans/incremental-process-list-refetch.md).
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "started_at": started_at.isoformat() if started_at else None,
            "completed_at": completed_at.isoformat() if completed_at else None,
            "run_length": run_length,
        }

    def to_detail_dict(self, project_id: str):
        """Full single-version detail EXCEPT outputs (the get_process_version tool).

        Reuses the full to_dict body minus the outputs key — outputs are fetched
        separately via get_process_version_outputs so a version drill-down doesn't pay
        for the dataset URL map when it isn't needed. Same eager-loading requirements as
        to_dict(verbose=True).
        """
        detail = self.to_dict(project_id, verbose=True)
        detail.pop("outputs", None)
        return detail

    @staticmethod
    def _rollup_state(fragment_states) -> ProcessState:
        """Derive a version's state from its fragments' states.

        - all fragments DONE  → DONE
        - any FAILED, none still queued/starting/running → FAILED
        - any RUNNING → RUNNING; else any STARTING → STARTING; else QUEUED

        With a single fragment (this plan's 1:1:1 case) this is identical to that fragment's
        state — i.e. identical to today's version state. A version with no fragments (should not
        happen for a live version) is treated as QUEUED.
        """
        states = set(fragment_states)
        if not states:
            return ProcessState.QUEUED
        if states == {ProcessState.DONE}:
            return ProcessState.DONE
        non_terminal = states & {ProcessState.QUEUED, ProcessState.STARTING, ProcessState.RUNNING}
        if ProcessState.FAILED in states and not non_terminal:
            return ProcessState.FAILED
        if ProcessState.RUNNING in states:
            return ProcessState.RUNNING
        if ProcessState.STARTING in states:
            return ProcessState.STARTING
        return ProcessState.QUEUED

    async def record_state(self, db: AsyncSession, new_state: ProcessState, project_id: str = None,
                           batch_id: str = None):
        """Orchestration entry point: set this version's fragment(s) to `new_state`, then roll up.

        `batch_id` scopes WHICH fragments move (subplan 05):

        - `batch_id` given — set only the fragments bound to THAT batch. A batch monitor's live
          transitions (STARTING/RUNNING, and pre-pod FAILED) must use this: a version now holds
          fragments from many sources (this batch's LAUNCHED fragments, plus LINKED fragments
          already DONE at resolution with no batch, plus ATTACHED fragments bound to a DIFFERENT
          batch), and one batch's transition must never clobber the others — a blanket set would
          knock linked-DONE fragments back to RUNNING, and with no batch to re-complete them the
          version would hang RUNNING forever.
        - `batch_id` None — set ALL of the version's fragments. Used only for version-LEVEL outcomes
          that legitimately apply to everything: a pre-launch failure (balance/env/storage error, no
          batch exists yet) or the degenerate whole-dataset DONE/FAILED. With a single batch holding
          every fragment, batch-scoped and version-scoped are identical, so the non-fanout path is
          byte-identical to before.

        The version state is then re-derived from ALL fragments by update_state (the single writer),
        regardless of scope — so linked-DONE + launched-RUNNING ⇒ RUNNING, all DONE ⇒ DONE, etc.
        """
        stmt = select(VersionFragment).where(VersionFragment.process_version_id == self.id)
        if batch_id is not None:
            stmt = stmt.where(VersionFragment.batch_id == batch_id)
        fragments = (await db.execute(stmt)).scalars().all()
        for fragment in fragments:
            fragment.state = new_state
        await self.update_state(db, project_id)

    async def update_state(self, db: AsyncSession, project_id: str = None):
        """Recompute and persist this version's state from its fragments, then broadcast.

        This is the SINGLE writer of ProcessVersion.state: the value is always derived from the
        version's fragments (never set directly by orchestration). Invoked from the model layer —
        VersionFragment.save() / ProcessVersion.record_state() — so the derive-and-persist
        invariant can't be bypassed at a call site.

        Args:
            db: Database session
            project_id: Optional project_id to avoid lazy loading (pass if available)
        """
        import logging
        from backend.services.websocket_service import ws_manager

        logger = logging.getLogger(__name__)

        result = await db.execute(
            select(VersionFragment.state).where(VersionFragment.process_version_id == self.id)
        )
        new_state = ProcessVersion._rollup_state(result.scalars().all())

        logger.info(f"Updating process state: {self.process_id} v{self.version} -> {new_state.value}")
        self.state = new_state

        await db.commit()

        # Broadcast a bare refetch signal. The socket is a global, unauthenticated fan-out, so
        # it must never carry process/project ids, dataset ids, or output /files/ URLs — the
        # sole frontend consumer ignores the body and refetches through the access-checked
        # REST endpoints instead. `project_id` is kept in the signature for the later
        # per-project scoping work. See docs/plans/done/ws-data-leak-fixes.md.
        logger.info(f"Broadcasting state refetch signal: {self.process_id} v{self.version}")
        await ws_manager.broadcast_state({"refetch": True})

    async def add_log_entry(self, db: AsyncSession, message: str):
        """Add a log entry and broadcast to connected clients"""
        log_entry = ProcessLog(
            process_id=self.process_id,
            version=self.version,
            timestamp=datetime.utcnow(),
            message=message
        )

        db.add(log_entry)
        await db.commit()

        # Broadcast to connected WebSocket clients
        from backend.services.websocket_service import ws_manager
        await ws_manager.broadcast_log(self.process_id, log_entry.to_dict())

    @staticmethod
    async def monitor_job(batch_id: str):
        """Monitor a Batch's K8s job and roll its version's state up accordingly.

        Keyed per BATCH — one batch is one k8s Job/pod. Can be called both when a batch's job is
        first created and on backend restart to resume monitoring. Uses LogManager for all log
        retrieval.

        Args:
            batch_id: Batch id (also the k8s Job name).
        """
        from backend.services.job_orchestrator import get_job_status
        from backend.services.k8s_client import k8s_clients
        from backend.models.cluster import get_cluster_for_process_version
        from backend.services.log_manager import LogManager
        from backend.database import async_session_maker
        from kubernetes_asyncio.client.exceptions import ApiException
        import logging

        logger = logging.getLogger(__name__)
        logger.info(f"🔍 Monitoring batch: {batch_id}")

        # Initialize log manager
        log_manager = LogManager(batch_id)

        try:
            async with async_session_maker() as db:
                from sqlalchemy.orm import selectinload

                # Fetch the batch with its version (datasets, process) and fragments loaded.
                stmt = select(Batch).options(
                    selectinload(Batch.version).selectinload(ProcessVersion.datasets),
                    selectinload(Batch.version).selectinload(ProcessVersion.process),
                    selectinload(Batch.fragments),
                ).where(Batch.id == batch_id)
                result = await db.execute(stmt)
                batch = result.scalar_one_or_none()

                if not batch:
                    logger.error(f"Batch not found: {batch_id}")
                    return

                process_version = batch.version
                if not process_version:
                    logger.error(f"Version not found for batch: {batch_id}")
                    return

                # Skip if already in terminal state
                if process_version.state in [ProcessState.DONE, ProcessState.FAILED]:
                    logger.info(f"Process already in terminal state {process_version.state}, skipping")
                    return

                process = process_version.process

                if not process:
                    logger.error(f"Process not found for batch: {batch_id}")
                    return

                # Check if job was already created
                if not batch.k8s_job_name:
                    logger.error(f"No K8s job name found for batch {batch_id} - cannot monitor")
                    await process_version.add_log_entry(db, "ERROR: No K8s job was created for this process")
                    # Batch-scoped: fail only this batch's fragments (subplan 05).
                    await process_version.record_state(db, ProcessState.FAILED, process.project_id,
                                                       batch_id=batch.id)
                    return

                job_name = batch.k8s_job_name
                cluster = await get_cluster_for_process_version(db, process_version)
                k8s_client = k8s_clients.get(cluster)

                # Heartbeat: claim this batch as monitored before any long-running K8s I/O, so the
                # orphan sweep doesn't see a NULL/stale heartbeat and double-attach. Refreshed in the
                # wait/watch loops below. See docs/plans/db-monitor-resilience-retry-and-sweep.md.
                batch.last_monitored_at = datetime.utcnow()

                # End the preamble read transaction before the first blocking K8s call so the
                # pooled connection isn't parked idle-in-transaction across it (see
                # docs/plans/done/db-pool-commit-before-k8s-io.md). commit() (not rollback()) keeps the
                # already-loaded process/process_version/batch readable under expire_on_commit=False.
                await db.commit()

                # Check current job status immediately
                try:
                    current_status = await get_job_status(job_name, k8s_client)
                    logger.info(f"Current K8s job status: {current_status}")
                except ApiException as e:
                    if e.status == 404:
                        # Job gone (TTL-reaped before we witnessed its status). Storage is now the
                        # source of truth — recover via the completion marker instead of blindly
                        # failing (this is one of the 11-06 "completed-but-unrecorded" cases).
                        logger.warning(f"Job {job_name} not found (deleted by TTL)")
                        await ProcessVersion._resolve_ttl_404(
                            batch, process_version, process, job_name, db, logger, log_manager, k8s_client
                        )
                        return
                    else:
                        raise

                # If job already completed, process it directly
                if current_status in ["succeeded", "failed"]:
                    logger.info(f"Job already completed with status: {current_status}")
                    await log_manager.finalize_logs()
                    await ProcessVersion._handle_job_completion(
                        batch, process_version, process, job_name, current_status, db, logger, k8s_client
                    )
                    return

                # Wait for pod if still queued or starting (STARTING = pod coming up, e.g. on
                # backend restart mid-startup — resume waiting for the container to run).
                if process_version.state in [ProcessState.QUEUED, ProcessState.STARTING]:
                    logger.info(f"Job is queued/starting, waiting for pod to start")
                    pod_name = await ProcessVersion._wait_for_pod(
                        batch, process_version, process, job_name, db, logger, log_manager, k8s_client
                    )

                    # Refresh version + batch state (both were written during the wait, some from
                    # LogManager's own session — refresh picks up the committed values).
                    await db.refresh(process_version)
                    await db.refresh(batch)

                    # The refresh re-opened a read transaction; end it before the next K8s call.
                    await db.commit()

                    # Check if job completed during wait
                    if process_version.state in [ProcessState.QUEUED, ProcessState.STARTING]:
                        final_status = await get_job_status(job_name, k8s_client)
                        if final_status in ["succeeded", "failed"]:
                            logger.info(f"Job completed during wait with status: {final_status}")
                            await log_manager.finalize_logs()
                            await ProcessVersion._handle_job_completion(
                                batch, process_version, process, job_name, final_status, db, logger, k8s_client
                            )
                            return

                    # If pod started successfully, begin log retrieval
                    if pod_name and process_version.state == ProcessState.RUNNING:
                        await log_manager.start_retrieval()

                # Watch for completion using Kubernetes Watch API
                if process_version.state == ProcessState.RUNNING:
                    logger.info(f"Job is running, watching for completion")

                    # If not already retrieving logs (e.g., on restart), start now
                    if batch.log_retrieval_state not in ["streaming", "complete"]:
                        await log_manager.start_retrieval()

                    # Use a bounded timeout so the watch never silently expires and leaves
                    # the process stuck at RUNNING. After each expiry we poll the actual job
                    # status before re-watching.
                    #
                    # No DB transaction may be open across watch_job / the re-poll K8s calls.
                    # The watch-loop body emits no SQL of its own; terminal/TTL paths go through
                    # _handle_job_completion / update_state / add_log_entry, which all commit. End
                    # any transaction left by the preamble before entering the loop.
                    await db.commit()
                    while True:
                        # Heartbeat for the orphan sweep, refreshed each watch iteration. watch_job
                        # blocks up to its 300s timeout, so this is the coarsest heartbeat cadence —
                        # settings.monitor_stale_seconds (900s) is sized to stay well above it. The
                        # commit ends the transaction before the watch (no SQL may be open across it).
                        batch.last_monitored_at = datetime.utcnow()
                        await db.commit()

                        final_status = None
                        async for job in k8s_client.watch_job(job_name, timeout_seconds=300):
                            status = job.status
                            if status.succeeded:
                                final_status = "succeeded"
                                break
                            elif status.failed:
                                final_status = "failed"
                                break

                        if final_status:
                            await log_manager.finalize_logs()
                            await ProcessVersion._handle_job_completion(
                                batch, process_version, process, job_name, final_status, db, logger, k8s_client
                            )
                            break

                        # Watch expired without a terminal event — poll before re-watching
                        try:
                            polled_status = await get_job_status(job_name, k8s_client)
                        except ApiException as e:
                            if e.status == 404:
                                logger.warning(f"Job {job_name} not found during poll (deleted by TTL)")
                                await ProcessVersion._resolve_ttl_404(
                                    batch, process_version, process, job_name, db, logger, log_manager, k8s_client
                                )
                                break
                            raise

                        if polled_status in ["succeeded", "failed"]:
                            await log_manager.finalize_logs()
                            await ProcessVersion._handle_job_completion(
                                batch, process_version, process, job_name, polled_status, db, logger, k8s_client
                            )
                            break

                        logger.info(f"Watch expired for {job_name}, job still running, re-watching")

        except Exception as e:
            # A caught exception means the MONITOR had a problem (pool timeout, K8s API 5xx,
            # network blip, a bug in this code) — it is NEVER the signal that the JOB failed.
            # Every genuine job failure is detected explicitly above (pod/job error status, pod
            # exit code via K8s status, the TTL-404-marker path). So this handler must never
            # record a terminal state: it logs, finalizes logs, and leaves the version state
            # untouched (queued/starting/running). The orphan sweep (resume_orphaned_monitors)
            # re-attaches a fresh monitor, which reconciles against K8s and records the true
            # outcome. See docs/plans/db-monitor-resilience-retry-and-sweep.md.
            logger.error(
                f"❌ Job monitoring error (state left untouched; sweep will re-attach): "
                f"batch {batch_id} - {str(e)}",
                exc_info=True,
            )
            try:
                await log_manager.finalize_logs()
            except Exception as inner_e:
                logger.error(f"Failed to finalize logs after monitoring error: {inner_e}", exc_info=True)

    @staticmethod
    async def resume_orphaned_monitors(respect_heartbeat: bool = True):
        """Re-attach monitors to orphaned non-terminal versions and reap terminal-but-live Jobs.

        Called once at startup (respect_heartbeat=False) and then periodically (respect_heartbeat=
        True). See docs/plans/db-monitor-resilience-retry-and-sweep.md.

        Recover: find batches of non-terminal versions with no live monitor and start a fresh
        monitor_job for each. monitor_job is self-reconciling — it re-checks K8s (including the
        TTL-404-marker path), so even a batch whose Job already finished resolves the version to
        DONE/FAILED instead of stranding.

        Reap: list live K8s Jobs per cluster; any whose batch's version is already terminal and
        which has no live monitor is a leftover (failed inline reap, or a crash-before-delete race)
        — delete it to release the pod + Kueue Workload.

        Liveness is read from the batch's last_monitored_at heartbeat: NULL or older than
        settings.monitor_stale_seconds means "no live monitor". On startup the heartbeats left by
        now-dead monitors may still look recent, so respect_heartbeat=False ignores them (this fresh
        process has no monitors yet) and recovers/reaps unconditionally.
        """
        from sqlalchemy import or_
        from backend.database import async_session_maker
        from backend.config import settings
        from backend.services.k8s_client import k8s_clients
        from backend.models.cluster import Cluster
        import logging

        logger = logging.getLogger(__name__)
        stale_before = datetime.utcnow() - timedelta(seconds=settings.monitor_stale_seconds)
        non_terminal = [ProcessState.QUEUED, ProcessState.STARTING, ProcessState.RUNNING]

        # --- Recover: re-attach monitors to orphaned batches of non-terminal versions ---
        async with async_session_maker() as db:
            conds = [ProcessVersion.state.in_(non_terminal)]
            if respect_heartbeat:
                # Only batches whose Job already exists — skip ones still in run_task's pre-job
                # setup (no k8s_job_name yet), which run_task is actively driving. And only those
                # whose monitor is dead/stale (NULL heartbeat = never monitored, or heartbeat old).
                conds.append(Batch.k8s_job_name.isnot(None))
                conds.append(or_(Batch.last_monitored_at.is_(None),
                                 Batch.last_monitored_at < stale_before))
            orphaned = (await db.execute(
                select(Batch).join(ProcessVersion, Batch.process_version_id == ProcessVersion.id)
                .where(*conds)
            )).scalars().all()

            orphan_batch_ids = []
            for batch in orphaned:
                logger.info(f"Re-attaching monitor: batch {batch.id} (job={batch.k8s_job_name})")
                # Claim it (write a fresh heartbeat) before spawning, so a concurrent/next sweep
                # doesn't double-attach in the window before the new monitor's own first heartbeat.
                batch.last_monitored_at = datetime.utcnow()
                orphan_batch_ids.append(batch.id)
            await db.commit()

        for batch_id in orphan_batch_ids:
            asyncio.create_task(ProcessVersion.monitor_job(batch_id))

        # --- Reap: delete terminal-but-live Jobs across all active clusters ---
        async with async_session_maker() as db:
            clusters = (await db.execute(select(Cluster).where(Cluster.active == True))).scalars().all()
            for cluster in clusters:
                kc = k8s_clients.get(cluster)
                try:
                    jobs = await kc.list_jobs()
                except Exception as e:
                    # Per-cluster degradation (a cluster briefly unreachable must not abort the
                    # sweep for the others). Logged, not swallowed (CLAUDE.md rule 8).
                    logger.warning(f"Reap: cannot list jobs on cluster {cluster.name}: {e}")
                    continue

                job_names = [j.metadata.name for j in jobs if j.metadata and j.metadata.name]
                if not job_names:
                    continue

                terminal = (await db.execute(
                    select(Batch).join(ProcessVersion, Batch.process_version_id == ProcessVersion.id)
                    .where(
                        Batch.k8s_job_name.in_(job_names),
                        ProcessVersion.state.in_([ProcessState.DONE, ProcessState.FAILED]),
                    )
                )).scalars().all()

                for batch in terminal:
                    # If a monitor is still live (recent heartbeat), it will reap inline on
                    # completion — leave it. Only reap genuinely unmonitored leftovers.
                    if respect_heartbeat and batch.last_monitored_at and batch.last_monitored_at >= stale_before:
                        continue
                    logger.info(f"Reaping terminal-but-live job {batch.k8s_job_name} (batch {batch.id})")
                    await ProcessVersion._reap_job(kc, batch.k8s_job_name, logger)

        # --- Sweep stranded RUNNING fragment_store entries (subplan 05) ---
        await ProcessVersion._sweep_stranded_store_entries(stale_before)

    @staticmethod
    async def _sweep_stranded_store_entries(stale_before):
        """Fail fragment_store entries stuck RUNNING with no live attempt behind them.

        A key resolves to ATTACH while its entry is RUNNING, so a RUNNING entry whose attempt
        actually died (backend crashed after claiming the key but before/within its batch) would
        otherwise strand every future version attaching to that key — forever. There is no
        self-healing for it the way a terminal batch heals its own keys via _terminalize_batch, so
        this sweep closes the gap: RUNNING → FAILED (retryable; a later re-run recomputes) when no
        attempt can still produce it. Conservative — never touches an entry whose attempt may still
        be in flight:

        - batch_id NULL (claimed, never bound to a batch — crash before batching): FAIL iff stale
          (older than the monitor-stale window), so the brief in-run_task claim→bind window is safe.
        - batch gone (reaped/deleted) with the entry still RUNNING: FAIL.
        - owning version TERMINAL but entry still RUNNING (terminalize crashed mid-way): consult the
          store marker — present ⟹ DONE (recover), absent ⟹ FAILED.
        - owning version NON-terminal: leave it (the attempt is still live; its completion heals it).
        """
        import logging
        import fsspec
        from backend.database import async_session_maker
        from backend.services.storage_service import get_storage_base_url, get_fsspec_storage_options
        logger = logging.getLogger(__name__)

        async with async_session_maker() as db:
            running = (await db.execute(select(FragmentStore).where(
                FragmentStore.status == ProcessState.RUNNING))).scalars().all()
            if not running:
                return

            # Cache (storage_base, fs) per project for the marker-presence checks.
            fs_cache = {}

            async def _fs_for(project_id):
                if project_id not in fs_cache:
                    sb = await get_storage_base_url(db, project_id)
                    opts = await get_fsspec_storage_options(db, project_id)
                    fs_cache[project_id] = (sb, fsspec.filesystem(sb.split('://')[0], **opts))
                return fs_cache[project_id]

            # Resolve each entry's owning batch → version → process up front (before any storage IO).
            plan = []  # (entry, verdict) where verdict in {"fail", "check", "skip"} (+ project for check)
            for entry in running:
                if entry.batch_id is None:
                    plan.append((entry, "fail" if (entry.updated_at and entry.updated_at < stale_before) else "skip", None))
                    continue
                batch = (await db.execute(select(Batch).where(Batch.id == entry.batch_id))).scalar_one_or_none()
                if batch is None:
                    plan.append((entry, "fail", None))
                    continue
                pv = (await db.execute(select(ProcessVersion).where(
                    ProcessVersion.id == batch.process_version_id))).scalar_one_or_none()
                if pv is None or pv.state not in (ProcessState.DONE, ProcessState.FAILED):
                    plan.append((entry, "skip", None))
                    continue
                proc = (await db.execute(select(Process).where(Process.id == pv.process_id))).scalar_one_or_none()
                plan.append((entry, "check", proc.project_id if proc else None))

            await db.commit()  # free the pooled connection before the synchronous storage checks

            changed = 0
            for entry, verdict, project_id in plan:
                if verdict == "skip":
                    continue
                if verdict == "fail":
                    entry.status = ProcessState.FAILED
                    entry.updated_at = datetime.utcnow()
                    changed += 1
                    continue
                # verdict == "check": owning version terminal but entry still RUNNING.
                present = False
                if project_id is not None:
                    sb, fs = await _fs_for(project_id)
                    marker = f"{sb}/{ProcessVersion._store_output_location(entry.content_key)}/info.json"
                    present = fs.exists(marker.split('://', 1)[1])
                if present:
                    entry.status = ProcessState.DONE
                    entry.output_location = ProcessVersion._store_output_location(entry.content_key)
                else:
                    entry.status = ProcessState.FAILED
                entry.updated_at = datetime.utcnow()
                changed += 1
            if changed:
                await db.commit()
                logger.info(f"Store sweep: resolved {changed} stranded RUNNING fragment_store entry(ies)")

    @staticmethod
    async def _completion_marker_present(db: AsyncSession, process: "Process", version: int) -> bool:
        """Does the durable version-level completion marker exist in storage?

        The runner writes {storage_base}/processes/{process_id}/{version}/info.json as its last act
        on a successful run (ymerflow_runner/runner.py). Its presence is the storage-side truth that
        the job completed successfully; absence means it did not. Consulted ONLY on the TTL-404 path
        (the Job is gone, so the ephemeral K8s exit code is no longer available).
        See docs/plans/db-monitor-resilience-retry-and-sweep.md.
        """
        from backend.services.storage_service import get_storage_base_url, get_fsspec_storage_options
        import fsspec

        storage_base = await get_storage_base_url(db, process.project_id)
        marker_url = f"{storage_base}/processes/{process.id}/{version}/info.json"
        storage_options = await get_fsspec_storage_options(db, process.project_id)
        fs = fsspec.filesystem(storage_base.split('://')[0], **storage_options)

        # End the read transaction before the synchronous storage call so the pooled connection
        # isn't parked idle-in-transaction across it (same discipline as _create_outputs).
        await db.commit()
        return fs.exists(marker_url.split('://', 1)[1])

    @staticmethod
    async def _resolve_ttl_404(batch: "Batch", process_version: "ProcessVersion", process: "Process", job_name: str,
                               db: AsyncSession, logger, log_manager, k8s_client):
        """Resolve a job whose K8s Job vanished (TTL-reaped before we witnessed its status).

        Storage is the source of truth once the Job is gone: a completion marker present means the
        run succeeded (record outputs + DONE); absent means it did not successfully complete
        (FAILED). This is the ONLY place the monitor terminalizes on something other than a
        directly-witnessed K8s terminal status, and it is still an authoritative (durable) signal.
        See docs/plans/db-monitor-resilience-retry-and-sweep.md.
        """
        await log_manager.finalize_logs()
        if await ProcessVersion._completion_marker_present(db, process, process_version.version):
            logger.info(f"Job {job_name} TTL-reaped but completion marker present → treating as succeeded")
            await process_version.add_log_entry(
                db, "Job was cleaned up by Kubernetes TTL controller after completing successfully; "
                    "recovering outputs from storage")
            await ProcessVersion._handle_job_completion(
                batch, process_version, process, job_name, "succeeded", db, logger, k8s_client
            )
        else:
            logger.warning(f"Job {job_name} TTL-reaped with no completion marker → FAILED")
            await process_version.add_log_entry(
                db, "Job was cleaned up by Kubernetes TTL controller (no completion marker found)")
            # Batch-scoped: fail only this batch's fragments (subplan 05).
            await process_version.record_state(db, ProcessState.FAILED, process.project_id,
                                               batch_id=batch.id)

    @staticmethod
    async def _reap_job(k8s_client, job_name: str, logger):
        """Delete a terminal version's K8s Job, releasing its pod and Kueue Workload.

        Called inline whenever the monitor sets a terminal state on a path where the Job may still
        exist. The pod has already exited (backoff_limit=0 + restart_policy=Never), so nothing
        running is harmed — this just frees the Kueue quota the finished Job's Workload still holds,
        immediately rather than waiting out the TTL. Best-effort: a 404 means it's already gone; an
        unreachable cluster is logged, not fatal (matches the cancel path, routers/processes.py).
        See docs/plans/db-monitor-resilience-retry-and-sweep.md.
        """
        from kubernetes_asyncio.client.exceptions import ApiException
        if not job_name or k8s_client is None:
            return
        try:
            await k8s_client.delete_job(job_name)
        except ApiException as e:
            if e.status == 404:
                return
            logger.warning(f"Could not reap K8s job {job_name}: {e}")
        except Exception as e:
            logger.warning(f"Could not reap K8s job {job_name}: {e}")

    @staticmethod
    async def _wait_for_pod(batch: "Batch", process_version: "ProcessVersion", process: "Process", job_name: str, db: AsyncSession, logger, log_manager, k8s_client):
        """Wait for pod to start and transition to RUNNING state.

        Uses LogManager for all log and event retrieval. The billing clock (started_at) and the
        monitor heartbeat (last_monitored_at) live on the batch.

        Args:
            log_manager: LogManager instance for event/log retrieval
            k8s_client: K8sClient for the cluster this job was launched on

        Returns pod_name if successful, None otherwise.
        """
        from backend.services.job_orchestrator import get_job_status

        wait_start_time = datetime.utcnow()
        last_status_log_time = wait_start_time
        status_log_interval = 30
        pod_name = None

        while True:
            # Check for early completion
            early_status = await get_job_status(job_name, k8s_client)
            if early_status in ["succeeded", "failed"]:
                logger.info(f"Job completed quickly with status: {early_status}")
                return None  # Caller will handle completion

            # Check for pod
            pod = await k8s_client.get_pod_for_job(job_name)
            if pod:
                pod_name = pod.metadata.name

                # Retrieve job and pod events early
                await log_manager._retrieve_job_events(batch, db)
                await log_manager._retrieve_pod_events(batch, pod_name, db)

                # Check for pod-level errors (before container runs)
                has_error, error_msg = await k8s_client.get_pod_error_status(pod_name)
                if has_error:
                    logger.error(f"Pod error detected: {error_msg}")
                    await process_version.add_log_entry(db, f"ERROR: {error_msg}")

                    # CRITICAL: Retrieve actual container logs before failing
                    # The error_msg only contains Kubernetes metadata (exit code, reason)
                    # but not the actual stdout/stderr from the container
                    logger.info(f"Retrieving container logs for failed pod {pod_name}")
                    await log_manager._retrieve_historical_logs(batch, pod_name, db)

                    # Batch-scoped: fail only THIS batch's fragments — never clobber linked-DONE or
                    # another batch's attached fragments (subplan 05).
                    await process_version.record_state(db, ProcessState.FAILED, process.project_id,
                                                       batch_id=batch.id)
                    # Terminal state set with the Job likely still present → reap it inline to free
                    # the pod + Kueue Workload immediately (the pod has already failed, backoff_limit=0).
                    await ProcessVersion._reap_job(k8s_client, job_name, logger)
                    return None

                # Pod exists with no pod-level error: it's coming up (scheduled / pulling image /
                # ContainerCreating) but its container isn't running yet. Move to STARTING and start
                # the billing clock here (from when the pod started coming up, not from submission).
                # Guarded so a re-observation doesn't reset the timestamp. The clock lives on the batch.
                if process_version.state == ProcessState.QUEUED:
                    if not batch.started_at:
                        batch.started_at = datetime.utcnow()
                    # Batch-scoped: move only this batch's fragments (linked/attached untouched).
                    await process_version.record_state(db, ProcessState.STARTING, process.project_id,
                                                       batch_id=batch.id)

                # Check if container is running
                if await k8s_client.is_pod_container_running(pod_name):
                    await process_version.record_state(db, ProcessState.RUNNING, process.project_id,
                                                       batch_id=batch.id)
                    await process_version.add_log_entry(db, f"Pod {pod_name} started")
                    return pod_name
            else:
                # No pod yet - check for job-level errors
                has_job_error, job_error_msg = await k8s_client.get_job_error_status(job_name)
                if has_job_error:
                    logger.error(f"Job error detected: {job_error_msg}")
                    await process_version.add_log_entry(db, f"ERROR: {job_error_msg}")

                    # Retrieve job events
                    await log_manager._retrieve_job_events(batch, db)

                    # Batch-scoped: fail only this batch's fragments (subplan 05).
                    await process_version.record_state(db, ProcessState.FAILED, process.project_id,
                                                       batch_id=batch.id)
                    # Reap the failed Job inline (frees its Kueue Workload immediately).
                    await ProcessVersion._reap_job(k8s_client, job_name, logger)
                    return None

            # Periodic status logging
            current_time = datetime.utcnow()
            if (current_time - last_status_log_time).total_seconds() >= status_log_interval:
                elapsed = int((current_time - wait_start_time).total_seconds())
                msg = f"Waiting for pod... ({elapsed}s elapsed)"
                logger.info(msg)
                await process_version.add_log_entry(db, msg)
                await db.commit()
                last_status_log_time = current_time

            # Heartbeat for the orphan sweep (refreshed every poll while waiting for the pod).
            batch.last_monitored_at = datetime.utcnow()

            # No DB transaction may be parked across the poll interval. The status-check and
            # event-retrieval helpers above (add_log_entry / record_state / _retrieve_* ) each
            # commit, so this also guarantees a clean slate for the next iteration's K8s calls.
            await db.commit()
            await asyncio.sleep(5)


    @staticmethod
    async def _handle_job_completion(
        batch: "Batch",
        process_version: "ProcessVersion",
        process: "Process",
        job_name: str,
        status: str,
        db: AsyncSession,
        logger,
        k8s_client
    ):
        """Handle job completion (success or failure).

        NOTE: Log retrieval is handled by LogManager before this is called.
        This method only handles costs, transactions, outputs, and state updates. The billing
        clock (started_at/completed_at) lives on the batch.

        Args:
            k8s_client: K8sClient for the cluster this job was launched on
        """
        from sqlalchemy.orm import selectinload

        # Set completed_at if not already set
        if not batch.completed_at:
            batch.completed_at = datetime.utcnow()

        # Calculate runtime
        if batch.started_at:
            runtime_seconds = (batch.completed_at - batch.started_at).total_seconds()
        else:
            runtime_seconds = 0

        # Persist the completed_at write and end the transaction before the K8s call below, so the
        # pooled connection isn't held idle-in-transaction across it.
        await db.commit()

        # Check if job hit deadline (timeout)
        has_error, error_msg = await k8s_client.get_job_error_status(job_name)
        if has_error and "deadline" in error_msg.lower():
            await process_version.add_log_entry(db, f"Job timed out: {error_msg}")
            status = "failed"  # Ensure timeout is treated as failure

        # Billing: release hold + charge actual cost via hook
        from backend.hooks import hooks
        await hooks.run_async.job_completed(db, process, process_version, runtime_seconds, status)
        await db.commit()

        fragments = batch.fragments  # eagerly loaded by monitor_job (selectinload(Batch.fragments))

        if ProcessVersion._is_fanout(fragments):
            # Fan-out (subplan 05): each fragment's state is derived from its content key's commit
            # marker (`fragments/{hash}/info.json` present ⟺ DONE — NOT the pod exit code, so one
            # failing fragment never condemns its batch-mates), and the store entries are rolled up.
            # A batch's fragments span versions: its own LAUNCHED fragments plus any ATTACHED
            # fragments other versions bound to it — so every touched version is assembled + rolled
            # up here, which is how an attached version's wait is fulfilled when the shared batch
            # finishes. Runs on both pod outcomes: a deadline/OOM that killed the pod after some
            # fragments finished still leaves those DONE (markers present) and the rest FAILED.
            from backend.services.storage_service import get_storage_base_url, get_fsspec_storage_options
            import fsspec
            storage_base = await get_storage_base_url(db, process.project_id)
            storage_options = await get_fsspec_storage_options(db, process.project_id)
            fs = fsspec.filesystem(storage_base.split('://')[0], **storage_options)
            await db.commit()  # free the pooled connection before synchronous storage IO

            await process_version.add_log_entry(db, f"Pod finished in {runtime_seconds:.1f}s; "
                                                    f"terminalizing {len(fragments)} fragment(s)")
            affected = await ProcessVersion._terminalize_batch(
                db, batch, fs, storage_base, process, process_version)

            # Assemble + roll up every version touched by this batch (the launching version and any
            # versions that attached to it). project_id is shared — links only exist within a project.
            for vid in (affected or {process_version.id}):
                stmt = select(ProcessVersion).options(
                    selectinload(ProcessVersion.datasets),
                    selectinload(ProcessVersion.process),
                ).where(ProcessVersion.id == vid)
                pv = (await db.execute(stmt)).scalar_one_or_none()
                if pv is None:
                    continue
                proc = pv.process or process
                try:
                    await pv._assemble_version_from_store(db, proc, fs, storage_base)
                except Exception as e:
                    logger.warning(f"Could not assemble v{pv.version} from store "
                                   f"(may be deferred/partial): {e}")
                await pv.update_state(db, proc.project_id)
                logger.info(f"🧩 Fan-out version rolled up: {pv.process_id} v{pv.version} → {pv.state}")

        elif status == "succeeded":
            await process_version.add_log_entry(db, f"Process completed in {runtime_seconds:.1f}s")

            # Create output datasets. The ONLY benign failure is the already-exists race: a
            # concurrent recovery attempt inserted these rows first (a unique/PK IntegrityError
            # at commit). That is the legitimate idempotency case — roll back the losing insert
            # and proceed to DONE. ANY OTHER error (a storage/credential failure such as a stale
            # 403, an unreadable manifest, …) is a genuine output-creation failure: mark the
            # version FAILED rather than leave a silent DONE-with-no-outputs. A blanket swallow
            # here once hid a stale-MinIO 403 for a long time (cleanup plan §6.2; CLAUDE.md
            # rule 8 — never swallow a real error).
            if not process_version.datasets:
                try:
                    await process_version._create_outputs(db, process, process_version)
                except IntegrityError:
                    await db.rollback()
                    logger.info("Output datasets already exist (concurrent recovery); continuing to DONE")
                except Exception as e:
                    await db.rollback()
                    import traceback
                    await process_version.add_log_entry(db, f"Output creation failed: {e}")
                    await process_version.add_log_entry(db, "=== Traceback ===")
                    for line in traceback.format_exc().split('\n'):
                        if line.strip():
                            await process_version.add_log_entry(db, line)
                    await process_version.add_log_entry(db, "=== End of traceback ===")
                    await process_version.record_state(db, ProcessState.FAILED, process.project_id)
                    logger.error(f"❌ Output creation failed: {process_version.process_id} "
                                 f"v{process_version.version}: {e}", exc_info=True)
                    return

            # Re-query with datasets loaded
            stmt = select(ProcessVersion).options(
                selectinload(ProcessVersion.datasets)
            ).where(
                ProcessVersion.id == process_version.id
            )
            result = await db.execute(stmt)
            process_version = result.scalar_one()

            await process_version.record_state(db, ProcessState.DONE, process.project_id)
            logger.info(f"✅ Process completed: {process_version.process_id} v{process_version.version}")

        else:  # failed
            await process_version.add_log_entry(db, f"Process failed after {runtime_seconds:.1f}s")
            await process_version.record_state(db, ProcessState.FAILED, process.project_id)
            logger.error(f"❌ Process failed: {process_version.process_id} v{process_version.version}")

        # Reap the finished Job inline (both success and failure). Its pod has already exited, and
        # logs were finalized to storage before this method was called, so deleting it only releases
        # the pod + Kueue Workload that would otherwise keep holding quota until the TTL. On the
        # TTL-404 recovery path the Job is already gone, so this is a tolerated 404. See the plan.
        await ProcessVersion._reap_job(k8s_client, job_name, logger)

    async def run_task(self, username: str):
        """Check balance, resolve dependencies, create K8s job, and monitor it.

        Runs entirely in the background after create_queued() returns the HTTP response.
        On any failure (including insufficient balance) the process state becomes FAILED.
        """
        from backend.services.job_orchestrator import create_job
        from backend.database import async_session_maker
        import logging

        logger = logging.getLogger(__name__)
        logger.info(f"🚀 Starting background task: {self.process_id} v{self.version}")

        try:
            async with async_session_maker() as db:
                from sqlalchemy.orm import selectinload
                from backend.models import Dataset, Environment, User
                from backend.config import settings

                # Fetch process version (with its fragments, so the single root fragment can be
                # bound to the batch we launch below).
                stmt = select(ProcessVersion).options(
                    selectinload(ProcessVersion.datasets),
                    selectinload(ProcessVersion.fragments),
                ).where(
                    ProcessVersion.process_id == self.process_id,
                    ProcessVersion.version == self.version
                )
                result = await db.execute(stmt)
                process_version = result.scalar_one_or_none()

                if not process_version:
                    logger.error(f"Process version not found: {self.process_id} v{self.version}")
                    return

                # Fetch process
                stmt = select(Process).where(Process.id == self.process_id)
                result = await db.execute(stmt)
                process = result.scalar_one_or_none()

                if not process:
                    logger.error(f"Process not found: {self.process_id}")
                    return

                # --- Balance check (via billing hook) ---
                stmt = select(User).where(User.username == username)
                result = await db.execute(stmt)
                user = result.scalar_one_or_none()

                if not user:
                    await process_version.add_log_entry(db, "ERROR: User not found")
                    await process_version.record_state(db, ProcessState.FAILED, process.project_id)
                    return

                from backend.hooks import hooks
                from backend.exceptions import UserError
                try:
                    await hooks.run_async.job_pre_run(db, user, process, process_version)
                except UserError as e:
                    await process_version.add_log_entry(db, f"ERROR: {e}")
                    await process_version.record_state(db, ProcessState.FAILED, process.project_id)
                    return
                except Exception as e:
                    logger.error(f"Unexpected error in job_pre_run hook: {e}", exc_info=True)
                    await process_version.add_log_entry(db, f"Internal error in job_pre_run: {e}")
                    await process_version.record_state(db, ProcessState.FAILED, process.project_id)
                    return

                # --- Resolve cluster for this job ---
                # Cluster choice was already made and validated at process-creation time (see
                # docs/plans/multi-cluster-selection.md) — process_version.k8s_cluster_id is set.
                from backend.models.cluster import get_cluster_for_process_version
                cluster = await get_cluster_for_process_version(db, process_version)

                # --- Resolve dependencies ---
                # Parameters are stored as storage URLs (s3://...) but extract_dependencies
                # looks for HTTP URL patterns — translate back before extraction.
                from backend.services.storage_service import translate_urls_in_dict as _translate_urls
                http_params = _translate_urls(process_version.parameters, to_storage=False)
                raw_dependencies = Process.extract_dependencies(http_params)
                dependencies = await Dataset.resolve_dependencies(db, raw_dependencies)
                process_version.dependencies = dependencies

                # Broadcast a bare refetch signal so the frontend refreshes and shows the
                # resolved dependency edges (payload-free — see the note in update_state).
                from backend.services.websocket_service import ws_manager
                await ws_manager.broadcast_state({"refetch": True})

                # --- Resolve the environment (its baked schemas carry the fan-out capability) ---
                # Read type/environment from THIS version, not the process — a later version with a
                # different environment must not change the image an already-queued job launches with.
                stmt = select(Environment).where(Environment.id == process_version.environment_id)
                result = await db.execute(stmt)
                environment = result.scalar_one_or_none()
                if not environment:
                    await process_version.add_log_entry(db, "ERROR: Environment not found")
                    await process_version.record_state(db, ProcessState.FAILED, process.project_id)
                    return

                # --- Fan-out (docs/plans/parallelization/03) ---
                # A fragmentable version fans out into one fragment per input part; a non-fragmentable
                # (or line-less-input) version stays the single root fragment. `fanout` is None for
                # the latter (the degenerate case, sent as today's bare payload — an old-environment
                # runner reads it unchanged) or a list of (part_path, narrowed_params) otherwise.
                fanout = await process_version._fanout_fragments(db, process, environment)

                # --- Partition the runnable fragments into batches (plan 04) ---
                # parallelism P (how many pods to spread across) rides in resource_requests,
                # validated positive at submit. The runnable fragments are dealt ROUND-ROBIN across
                # min(P, n_runnable) batches — one Kubernetes Job/pod each, looping its fragments
                # sequentially. Round-robin (not contiguous chunks) so uneven per-fragment cost
                # (long vs short lines) spreads evenly across pods. P is a CEILING: all batch Jobs
                # are created suspended and Kueue admits as many as cluster quota allows. Batching
                # never changes WHICH fragments run (03's "all run" still holds), nor the on-disk
                # result (each fragment writes its own part-keyed store dir, never batch-keyed) —
                # only how many pods carry them. Each batch's UUID is its k8s Job name; identity
                # lives in k8s labels/annotations (job_orchestrator). P=1 ⟹ one batch looping all
                # fragments ≡ plan 03. See docs/plans/parallelization/04-parallelism-batching.md.
                from backend.services.log_manager import LogRetrievalState
                parallelism = max(1, int((process_version.resource_requests or {}).get("parallelism", 1) or 1))

                def _new_batch(index):
                    b = Batch(
                        id=str(uuid.uuid4()),
                        process_version_id=process_version.id,
                        batch_index=index,
                        k8s_namespace=cluster.namespace,
                        log_retrieval_state=LogRetrievalState.NOT_STARTED,
                    )
                    db.add(b)
                    return b

                # batch_specs: ordered list of (Batch, launch_parameters) handed to create_job.
                if fanout is None:
                    # Degenerate / whole-dataset: exactly one fragment (root) → one batch regardless
                    # of P. The launch payload resolves each dataset `info.json` param to its root
                    # `.msgpack` (plan 10 §2) so an old-environment runner reads an openable data
                    # file, never a manifest; a legacy data-file param passes through verbatim, so a
                    # pre-plan-10 process still launches byte-identically with zero new reads.
                    batch = _new_batch(0)
                    for fragment in process_version.fragments:
                        fragment.batch_id = batch.id
                    launch_parameters = await process_version._resolve_launch_params(db, process)
                    batch_specs = [(batch, launch_parameters)]
                else:
                    # Fan-out + content-addressed store resolution (subplan 05). Replace the
                    # placeholder root fragment(s), then resolve each fragment's content key against
                    # the fragment_store: DONE → LINK (reference the stored output, run nothing),
                    # RUNNING → ATTACH (bind to the in-flight entry's batch, run nothing),
                    # FAILED/absent → LAUNCH (joins the launchable set). Only the launchable set is
                    # batched; linked/attached fragments are in NO batch of this version.
                    for fragment in list(process_version.fragments):
                        await db.delete(fragment)
                    await db.commit()

                    env_pin = environment.docker_image
                    resolution = await process_version._resolve_against_store(
                        db, process, process_version.type, env_pin, fanout)
                    launch = [r for r in resolution if r["decision"] == "launch"]
                    linked = [r for r in resolution if r["decision"] == "link"]
                    attached = [r for r in resolution if r["decision"] == "attach"]

                    n_runnable = len(launch)
                    n_batches = min(parallelism, n_runnable) if n_runnable else 0
                    batches = [_new_batch(i) for i in range(n_batches)]
                    launch_lists = [[] for _ in range(n_batches)]
                    for i, r in enumerate(launch):
                        b = batches[i % n_batches]
                        # Point the (already-claimed RUNNING) store entry at the batch computing it.
                        r_store = (await db.execute(select(FragmentStore).where(
                            FragmentStore.content_key == r["key"]))).scalar_one()
                        r_store.batch_id = b.id
                        db.add(VersionFragment(
                            process_version_id=process_version.id,
                            part_path=r["part_path"],
                            state=ProcessState.QUEUED,
                            batch_id=b.id,
                            content_key=r["key"],
                            output_location=process_version._store_output_location(r["key"]),
                        ))
                        # The pod learns its {hash} here (storage_context carries it; the runner
                        # writes the fragments/{hash}/info.json commit marker at that key).
                        launch_lists[i % n_batches].append(
                            {"part_path": r["part_path"], "parameters": r["narrowed"],
                             "fragment_hash": r["key"]})
                    # Linked: already DONE (a prior run's output), no batch of this version.
                    for r in linked:
                        db.add(VersionFragment(
                            process_version_id=process_version.id,
                            part_path=r["part_path"],
                            state=ProcessState.DONE,
                            batch_id=None,
                            content_key=r["key"],
                            output_location=r["store_output_location"],
                        ))
                    # Attached: bind to the in-flight entry's batch (another version is computing it);
                    # non-terminal until that batch terminalizes this key (then frozen to its outcome).
                    for r in attached:
                        db.add(VersionFragment(
                            process_version_id=process_version.id,
                            part_path=r["part_path"],
                            state=ProcessState.QUEUED,
                            batch_id=r["store_batch_id"],
                            content_key=r["key"],
                            output_location=r["store_output_location"],
                        ))
                    batch_specs = list(zip(batches, launch_lists))
                    await process_version.add_log_entry(
                        db, f"Resolved {len(resolution)} fragment(s) against the store: "
                            f"{len(launch)} launch, {len(linked)} link, {len(attached)} attach "
                            f"(parallelism={parallelism})")
                await db.commit()

                # Fan-out with NOTHING to launch (everything linked and/or attached): no pod runs or
                # is monitored. Linked fragments are already DONE; attached ones wait for the batch
                # they bound to (its completion terminalizes them and re-triggers this version's
                # assembly). Assemble now iff all fragments are already terminal, else just roll up.
                if fanout is not None and not batch_specs:
                    await process_version._finalize_no_launch(db, process)
                    return

                # --- Ensure storage credentials are ready before job launch ---
                from backend.services.storage_credentials import ensure_ready, get_strategy
                from backend.services.storage_protocols import get_protocol_handler
                from backend.models.project import Project
                from backend.models.storage_backend import StorageBackend
                stmt = select(Project).where(Project.id == process.project_id)
                result = await db.execute(stmt)
                project = result.scalar_one_or_none()
                if not project or not project.storage_backend_id:
                    await process_version.add_log_entry(db, "ERROR: Project has no storage backend assigned")
                    await process_version.record_state(db, ProcessState.FAILED, process.project_id)
                    return
                # Persist the resolved dependencies and end the read transaction before the storage
                # provisioning wait inside ensure_ready, so the connection isn't held across it.
                await db.commit()
                await ensure_ready(db, project)

                stmt = select(StorageBackend).where(StorageBackend.id == project.storage_backend_id)
                result = await db.execute(stmt)
                storage_backend = result.scalar_one_or_none()
                if not storage_backend:
                    await process_version.add_log_entry(db, "ERROR: Storage backend not found")
                    await process_version.record_state(db, ProcessState.FAILED, process.project_id)
                    return

                # --- Resolve the project's storage addressing via its StorageBackend's handler ---
                # The handler is the single addressing authority (docs/plans/per-project-storage-
                # routing.md): it produces the <scheme>://<bucket> base and the fsspec kwargs. The
                # pod receives **project-scoped** credentials only — never the backend's admin creds.
                handler = get_protocol_handler(storage_backend.protocol)
                storage_base = handler.storage_base_url(project, storage_backend)

                # Credential strategy is a per-backend property, resolved once. The actual
                # per-pod credential mint + storage_kwargs happens PER BATCH below: short-lived
                # mints a fresh credential and refresh token for each batch (the refresh endpoint
                # matches the token hash against ANY of the version's batches — see
                # routers/internal.py), so one shared mint would only authorise one pod.
                credential_strategy = storage_backend.credential_strategy

                # --- Resolve registry pull credentials for the Job's own image ---
                # Mirrors the storage-backend resolution above, for the third pluggable-backend
                # axis (docs/plans/registry-backend-hooks.md). Design decision 4: mint a per-Job
                # pull credential here, at Job-creation time, rather than relying on a long-lived
                # synced Secret — job_orchestrator.create_job() creates an ephemeral
                # dockerconfigjson Secret from this value, owned by the Job so it's garbage
                # collected alongside it.
                from backend.models.registry_backend import RegistryBackend
                from backend.services.registry_protocols import get_registry_protocol_handler
                stmt = select(RegistryBackend).where(RegistryBackend.active == True).order_by(RegistryBackend.sort_order)
                result = await db.execute(stmt)
                registry_backend = result.scalars().first()
                if not registry_backend:
                    await process_version.add_log_entry(db, "ERROR: No active registry backend configured")
                    await process_version.record_state(db, ProcessState.FAILED, process.project_id)
                    return

                registry_handler = get_registry_protocol_handler(registry_backend.protocol)
                # End the transaction (flushing any refresh_token_hash write above) before the
                # pull-credential resolution, which may block on the registry.
                await db.commit()
                registry_pull_credentials = await registry_handler.pull_credentials(registry_backend.config)

                # --- Create one K8s Job per batch ---
                # environment (resolved above, before fan-out) carries THIS version's image — a
                # later version with a different environment must not change an already-queued job's.
                # NOTE: started_at (the billing clock) is set per batch at the STARTING transition in
                # _wait_for_pod — when that pod starts coming up — NOT here at submission, so
                # queue-wait time is not billed. A job that fails before any pod exists keeps
                # started_at=None → runtime_seconds=0 (see _handle_job_completion).
                #
                # Each batch's Job name is that batch's own UUID; identity goes in k8s labels/
                # annotations, not the name. active_deadline_seconds is the whole-run budget T for
                # EVERY batch (un-scaled by batch size) — the pods run in parallel, each loops its
                # share within T; the runner enforces the per-fragment T/n budget in-loop. All
                # Jobs are created suspended; Kueue admits per quota.
                import secrets
                import hashlib
                batch_ids = []
                for batch, launch_parameters in batch_specs:
                    # Per-batch storage credential. short-lived mints a fresh credential + opaque
                    # refresh token for THIS batch (stored as a hash on the batch); static-key hands
                    # every pod the same persistent project-scoped credential.
                    job_expires_at = None
                    refresh_token = None
                    if credential_strategy == "short-lived":
                        strategy = get_strategy(credential_strategy)
                        # End the read transaction before minting credentials in a worker thread.
                        await db.commit()
                        mint_result = await asyncio.to_thread(strategy.mint, project, storage_backend)
                        project_scoped_creds = mint_result["credentials"]
                        job_expires_at = mint_result["expires_at"]
                        refresh_token = secrets.token_urlsafe(32)
                        batch.refresh_token_hash = hashlib.sha256(refresh_token.encode()).hexdigest()
                    else:
                        project_scoped_creds = {
                            "access_key": project.storage_access_key,
                            "secret_key": project.storage_secret_key,
                        }
                    storage_kwargs = handler.fsspec_kwargs(storage_backend, project_scoped_creds)

                    # End the transaction (flushing any refresh_token_hash write) before the
                    # (K8s-only, no-db) job creation; the k8s_job_name/namespace write re-opens it.
                    await db.commit()
                    job_name = await create_job(
                        docker_image=environment.docker_image,
                        batch_id=batch.id,
                        batch_index=batch.batch_index,
                        process_id=process_version.process_id,
                        version=process_version.version,
                        process_type=process_version.type,
                        parameters=launch_parameters,
                        resource_requests=process_version.resource_requests,
                        deadline_seconds=process_version.deadline_seconds,
                        project_id=process.project_id,
                        project_name=project.name,
                        process_name=process.name,
                        cluster=cluster,
                        storage_base=storage_base,
                        storage_kwargs=storage_kwargs,
                        registry_pull_credentials=registry_pull_credentials,
                        credential_strategy=credential_strategy,
                        expires_at=job_expires_at,
                        refresh_token=refresh_token
                    )
                    batch.k8s_job_name = job_name
                    batch.k8s_namespace = cluster.namespace
                    await db.commit()

                    logger.info(f"▶️ K8s job created: {job_name} (batch {batch.batch_index})")
                    await process_version.add_log_entry(db, f"K8s job created: {batch.k8s_namespace}.{batch.k8s_job_name}")
                    batch_ids.append(batch.id)

            # Delegate monitoring to one monitor per batch (each resumable on backend restart via
            # resume_orphaned_monitors). gather keeps run_task alive — and the tasks referenced —
            # until every batch's monitor finishes; recompute_state rolls the version up across them.
            await asyncio.gather(*(ProcessVersion.monitor_job(bid) for bid in batch_ids))

        except Exception as e:
            logger.error(f"❌ Process task error: {self.process_id} v{self.version} - {str(e)}", exc_info=True)
            try:
                async with async_session_maker() as db:
                    stmt = select(ProcessVersion).options(
                        selectinload(ProcessVersion.process)
                    ).where(
                        ProcessVersion.process_id == self.process_id,
                        ProcessVersion.version == self.version
                    )
                    result = await db.execute(stmt)
                    process_version = result.scalar_one_or_none()
                    if process_version:
                        await process_version.add_log_entry(db, f"Error: {str(e)}")
                        project_id = process_version.process.project_id if process_version.process else None
                        await process_version.record_state(db, ProcessState.FAILED, project_id)
            except Exception as inner_e:
                logger.error(f"Failed to update process state after task error: {inner_e}", exc_info=True)


    @staticmethod
    def _is_fanout(fragments) -> bool:
        """Whether this version fanned out (vs the single whole-dataset root fragment).

        Fan-out ⟺ not the degenerate case of exactly one fragment at `root`. The
        degenerate case keeps today's whole-dataset completion path byte-identical.
        """
        return not (len(fragments) == 1 and fragments[0].part_path == "root")

    async def _fanout_fragments(self, db: AsyncSession, process: "Process", environment):
        """The version's fan-out plan: None for a whole-dataset run, else a list of
        (part_path, narrowed_params) — one per input part.

        A process type declares its fan-out capability as `x-fragmentable` in its
        schema (baked into environment.process_types), normalized to `always` / `optional`
        / `never` (docs/plans/parallelization-fanout-mode.md §1): `always` fans out
        unconditionally; `optional` fans out iff the resolved per-run `fragmentable` flag is
        true; anything else (`never` / absent / stale pre-rename value) never fans out — see
        `_should_fan_out`. The per-run flag is resolved here: the version's own
        `self.fragmentable` if set, else the type's `x-fragmentable-default` (`"parts"` ⟹ True,
        anything else ⟹ False). The decision is domain-blind — no input-shape inspection (§4a).

        When fanning out, each dataset-valued parameter is read as an `info.json` manifest; the
        fragment universe is the UNION of part names across all of them (reuse.md "fragment
        universe"), and each fragment's inputs are narrowed to that part's data-file URL(s)
        (absent → null). An input with no parts (a line-less / single-flightline dataset) yields
        an empty universe → None → the degenerate whole run that writes a root, with no special
        branch. See docs/plans/parallelization/03-... and parallelization-fanout-mode.md.
        """
        import fsspec
        import json as _json
        from backend.services.storage_service import get_storage_base_url, get_fsspec_storage_options

        type_schema = (((environment.process_types or {}).get(self.type) or {})
                       .get("schema", {}) or {})
        cap = type_schema.get("x-fragmentable")
        params = self.parameters  # storage URLs

        # Resolve the per-run flag against the type default (only consulted for `optional`).
        if self.fragmentable is not None:
            fragmentable = self.fragmentable
        else:
            fragmentable = (type_schema.get("x-fragmentable-default") == "parts")

        # Capability + resolved flag decide fan-out, with no storage read and no domain
        # knowledge. Bail before touching storage when this version does not fan out.
        if not _should_fan_out(cap, fragmentable):
            return None

        manifest_urls = _collect_manifest_urls(params)
        if not manifest_urls:
            return None

        storage_base = await get_storage_base_url(db, process.project_id)
        storage_options = await get_fsspec_storage_options(db, process.project_id)
        fs = fsspec.filesystem(storage_base.split('://')[0], **storage_options)
        # End the read transaction before the synchronous storage reads (same discipline
        # as _create_outputs / _completion_marker_present).
        await db.commit()

        manifests = {}
        for url in manifest_urls:
            with fs.open(url.split('://', 1)[1], 'r') as f:
                manifests[url] = _json.load(f)

        part_names = set()
        for manifest in manifests.values():
            part_names |= set((manifest.get("parts") or {}).keys())
        if not part_names:
            return None  # no parts in any input → degenerate whole run (writes a root)

        return [(f"parts/{slug}", _narrow_params(params, manifests, slug))
                for slug in sorted(part_names)]

    async def _resolve_launch_params(self, db: AsyncSession, process: "Process"):
        """The NON-fan-out launch payload: stored params with each dataset `info.json` param
        resolved to its root data-file `.msgpack` (plan 10 §2).

        `run()` always wants a `.msgpack`, never an info.json — the info.json manifest is a
        coordinator-layer artifact that only reaches `run()` by accident when params pass
        through verbatim (plan 10 "the key observation"). This resolves it symmetrically with
        the fan-out path: there each param narrows to its part file; here each resolves to its
        root file. Old-environment runners therefore never see info.json.

        The optimisation (plan 10 §3): only `info.json` values need a manifest read; a legacy
        data-file param (`root.msgpack`/part) is already openable and passes through verbatim,
        so the common whole-dataset path with a legacy param does zero new storage reads. A
        rootless dataset or an unreadable manifest raises loudly (§4) rather than launching an
        un-openable reference. Stored `ProcessVersion.parameters` are untouched — only this
        launch payload is resolved, exactly as the fan-out path only resolves into launch_lists.
        """
        import fsspec
        import json as _json
        from backend.services.storage_service import get_storage_base_url, get_fsspec_storage_options

        info_urls = _collect_info_json_urls(self.parameters)
        if not info_urls:
            # Nothing to resolve (no params, or all data-file/legacy) — today's bare payload.
            return self.parameters

        storage_base = await get_storage_base_url(db, process.project_id)
        storage_options = await get_fsspec_storage_options(db, process.project_id)
        fs = fsspec.filesystem(storage_base.split('://')[0], **storage_options)
        # Commit before the synchronous storage reads (same discipline as _fanout_fragments).
        await db.commit()

        manifests = {}
        for url in info_urls:
            with fs.open(url.split('://', 1)[1], 'r') as f:
                manifests[url] = _json.load(f)
        return _resolve_root_params(self.parameters, manifests)

    @staticmethod
    def _store_output_location(content_key: str) -> str:
        """The key-derived store prefix (relative to storage_base): ``fragments/{hash}``.

        The DONE marker lives at ``{this}/info.json`` and the hashed input at
        ``{this}/task.json`` — a finished fragment is found by one GET of the former.
        """
        return f"fragments/{content_key}"

    async def _resolve_against_store(self, db: AsyncSession, process: "Process",
                                     process_type: str, env_pin: str, fanout):
        """Resolve each fanned-out fragment against the fragment_store → link / attach / launch.

        `fanout` is the list of (part_path, narrowed_params) from `_fanout_fragments`. For each,
        compute the content key and resolve it against the store, using the key's UNIQUE (primary
        key) constraint as the compare-and-swap — NO locking (decision 4):

        - DONE   → **link** (reference the stored output; run nothing).
        - RUNNING → **attach** (bind to the in-flight entry; run nothing).
        - FAILED → **launch**, claimed by a conditional FAILED→RUNNING update (retry in place).
        - absent → **launch**, claimed by inserting a fresh RUNNING row; a same-instant double
          insert loses the PK race (IntegrityError) and is re-read → link/attach.

        Each claim is committed immediately so the row is visible to a concurrent coordinator and
        the PK arbitrates. Returns a list of per-fragment dicts
        {part_path, narrowed, key, decision[, store_output_location, store_batch_id]}. task.json is
        written (idempotently) for every launched key before returning.
        """
        results = []
        launched_keys = []
        for part_path, narrowed in fanout:
            key = _content_key(process_type, env_pin, narrowed)
            row = (await db.execute(
                select(FragmentStore).where(FragmentStore.content_key == key))).scalar_one_or_none()
            decision = None
            if row is None:
                try:
                    db.add(FragmentStore(
                        content_key=key, status=ProcessState.RUNNING, batch_id=None,
                        output_location=self._store_output_location(key)))
                    await db.commit()
                    decision = "launch"
                except IntegrityError:
                    # Lost the insert race — another coordinator claimed this key this instant.
                    await db.rollback()
                    row = (await db.execute(
                        select(FragmentStore).where(FragmentStore.content_key == key))).scalar_one_or_none()
            if decision is None and row is not None:
                if row.status == ProcessState.DONE:
                    decision = "link"
                elif row.status == ProcessState.FAILED:
                    res = await db.execute(
                        update(FragmentStore)
                        .where(FragmentStore.content_key == key,
                               FragmentStore.status == ProcessState.FAILED)
                        .values(status=ProcessState.RUNNING, batch_id=None,
                                updated_at=datetime.utcnow()))
                    await db.commit()
                    if res.rowcount == 1:
                        decision = "launch"
                    else:
                        row = (await db.execute(select(FragmentStore).where(
                            FragmentStore.content_key == key))).scalar_one_or_none()
                        decision = "link" if (row and row.status == ProcessState.DONE) else "attach"
                else:  # RUNNING
                    decision = "attach"
            r = {"part_path": part_path, "narrowed": narrowed, "key": key, "decision": decision}
            if decision in ("link", "attach"):
                # Re-read to capture the entry's current output_location / owning batch.
                row = (await db.execute(select(FragmentStore).where(
                    FragmentStore.content_key == key))).scalar_one()
                r["store_output_location"] = row.output_location
                r["store_batch_id"] = row.batch_id
            else:
                launched_keys.append((key, narrowed))
            results.append(r)

        # Write task.json for every launched key (idempotent: content-addressed, a concurrent
        # attempt writes byte-identical bytes; holds only auth-free storage URLs, no secrets).
        if launched_keys:
            await self._write_task_jsons(db, process, process_type, env_pin, launched_keys)
        return results

    async def _write_task_jsons(self, db: AsyncSession, process: "Process",
                                process_type: str, env_pin: str, launched_keys):
        """Write ``fragments/{hash}/task.json`` for each launched key (hash(task.json) == hash)."""
        import fsspec
        from backend.services.storage_service import get_storage_base_url, get_fsspec_storage_options
        storage_base = await get_storage_base_url(db, process.project_id)
        storage_options = await get_fsspec_storage_options(db, process.project_id)
        fs = fsspec.filesystem(storage_base.split('://')[0], **storage_options)
        await db.commit()  # free the pooled connection before synchronous storage IO
        for key, narrowed in launched_keys:
            canonical = _canonical_task_json(process_type, env_pin, narrowed)
            path = f"{storage_base}/{self._store_output_location(key)}/task.json".split('://', 1)[1]
            with fs.open(path, 'w') as f:
                f.write(canonical)

    async def _finalize_no_launch(self, db: AsyncSession, process: "Process"):
        """Finalize a fan-out version that launched no pod (all fragments linked/attached).

        If every fragment is already terminal (pure link) assemble + roll up now; otherwise some
        fragment is attached to an in-flight batch — just roll up (RUNNING), and that batch's
        completion will terminalize the key and re-trigger this version's assembly.
        """
        import fsspec
        from backend.services.storage_service import get_storage_base_url, get_fsspec_storage_options
        all_frags = (await db.execute(
            select(VersionFragment).where(VersionFragment.process_version_id == self.id))).scalars().all()
        terminal = {ProcessState.DONE, ProcessState.FAILED}
        if all(f.state in terminal for f in all_frags):
            storage_base = await get_storage_base_url(db, process.project_id)
            storage_options = await get_fsspec_storage_options(db, process.project_id)
            fs = fsspec.filesystem(storage_base.split('://')[0], **storage_options)
            await db.commit()
            await self._assemble_version_from_store(db, process, fs, storage_base)
        await self.update_state(db, process.project_id)

    @staticmethod
    async def _terminalize_batch(db: AsyncSession, batch: "Batch", fs, storage_base: str,
                                 owning_process: "Process", owning_version: "ProcessVersion"):
        """Freeze every fragment bound to `batch`'s keys from the store commit markers, and roll
        the store entries up. Returns the set of process_version_ids touched (to assemble/roll up).

        The commit marker is written by the WINNING POD itself — a single atomic PutObject at
        ``fragments/{hash}/info.json`` (the pod's credential is scoped to that store dir; see
        cleanup §1). The backend writes NO marker and copies nothing; it only READS presence:

        1. Per-attempt DONE/FAILED is the presence of ``fragments/{hash}/info.json`` (present ⟺ the
           pod wrote it last+atomically ⟹ DONE; absent on a terminal batch ⟹ FAILED — a dead pod
           can't self-report). ``owning_*`` are retained for signature compatibility; the store path
           is key-derived, so attached fragments from other versions sharing this key settle from
           the same one check.
        2. For a DONE key the DB entry advances to DONE with its ``output_location``
           (``fragments/{hash}``); the version manifest later LINKS the marker's URLs in place.
        3. For a FAILED key only RUNNING→FAILED (never un-DONE a key — a later version's success must
           not retroactively un-fail an earlier one).

        The owning batch is the single writer per key (the DB unique-constraint CAS guarantees one
        launcher), so there is no write race on ``fragments/{hash}/info.json``.
        """
        affected = set()
        # The keys THIS batch launched (its own fragments carry batch_id == batch.id reliably).
        launched = (await db.execute(
            select(VersionFragment).where(VersionFragment.batch_id == batch.id))).scalars().all()
        keys = {f.content_key for f in launched if f.content_key}

        for key in keys:
            store_marker = (f"{storage_base}/{ProcessVersion._store_output_location(key)}"
                            f"/info.json").split('://', 1)[1]
            present = fs.exists(store_marker)

            entry = (await db.execute(select(FragmentStore).where(
                FragmentStore.content_key == key))).scalar_one_or_none()
            if present:
                if entry is not None and entry.status != ProcessState.DONE:
                    entry.status = ProcessState.DONE
                    entry.output_location = ProcessVersion._store_output_location(key)
                    entry.updated_at = datetime.utcnow()
            else:
                if entry is not None and entry.status == ProcessState.RUNNING:
                    entry.status = ProcessState.FAILED
                    entry.updated_at = datetime.utcnow()

            # Freeze EVERY non-terminal fragment bound to this key — the launcher AND any attached
            # ones in other versions (matched by key, not batch_id, so the small attach window where
            # an attached fragment's batch_id isn't yet the owner's can't strand it).
            for f in (await db.execute(select(VersionFragment).where(
                    VersionFragment.content_key == key))).scalars().all():
                if f.state not in (ProcessState.DONE, ProcessState.FAILED):
                    f.state = ProcessState.DONE if present else ProcessState.FAILED
                    affected.add(f.process_version_id)
        await db.commit()
        return affected

    async def _assemble_version_from_store(self, db: AsyncSession, process: "Process", fs, storage_base: str):
        """Assemble this fan-out version's output datasets from its fragments' store markers.

        Deferred until every fragment is terminal (a still-running launched or attached fragment
        means another pod is in flight — return and let its completion re-trigger). Then, for each
        DONE fragment, read its commit marker ``fragments/{hash}/info.json`` — written by the pod,
        the single marker spanning that fragment's outputs: ``{"outputs": {name: slice}}`` where each
        slice is a one-part manifest ``{id, mime_type, dataset_name, parts|files}`` listing the
        actual store URLs the pod wrote (NO second ``.index.json`` fetch, NO extension-swap).

        Dataset metadata (``mime_type``/``dataset_name``) comes from the FRAGMENTS, not the backend
        (cleanup §1 / version-fragments.md "Output layout and assembly"): grouping markers by output
        NAME, the FIRST marker (fragments read in a stable part_path order) supplies those scalars;
        the ``parts`` (and ``files``) maps are unioned across all fragments. Part file URLs point at
        wherever the bytes were first written — the store dir of this version's launched fragments,
        or a prior version's store dir for linked ones (link, not copy).

        The dataset ``id``, by contrast, is a fresh per-version ``uuid4`` — NOT taken from the
        marker. The id is only the Dataset row's PK and its ``/datasets/{id}/`` path segment; it is
        never a reuse key (downstream keys on the per-part store URLs, which link verbatim), so it
        just needs to be unique. The real per-version identity of an output is
        ``(process_version_id, dataset_name)`` — ``build_outputs`` keys the version's outputs map on
        ``dataset_name``, so it is unique per version by construction. Re-assembly (this method is
        re-triggered on every batch terminalization and on recovery) is idempotent on that key:
        if this version already recorded an output by this name, leave it (its fragment markers are
        write-once, so it already reflects the final content); otherwise create it with a fresh id.
        """
        import json as _json
        from backend.models import Dataset
        import logging
        logger = logging.getLogger(__name__)

        all_frags = (await db.execute(
            select(VersionFragment).where(VersionFragment.process_version_id == self.id))).scalars().all()
        terminal = {ProcessState.DONE, ProcessState.FAILED}
        if any(f.state not in terminal for f in all_frags):
            logger.info(f"Store assembly deferred for v{self.version}: "
                        f"{sum(1 for f in all_frags if f.state in terminal)}/{len(all_frags)} terminal")
            return

        # Collect per-output merged identity + parts across all DONE fragments, reading fragments in
        # a stable part_path order so "the first marker supplies the scalars" is deterministic.
        outputs = {}  # output_name -> {"id", "mime_type", "dataset_name", "files": {}, "parts": {}}
        for f in sorted((f for f in all_frags if f.state == ProcessState.DONE and f.content_key),
                        key=lambda f: f.part_path):
            marker_path = f"{storage_base}/{f.output_location}/info.json".split('://', 1)[1]
            try:
                with fs.open(marker_path, 'r') as fh:
                    marker = _json.load(fh)
            except FileNotFoundError:
                logger.warning(f"DONE fragment {f.content_key} has no store marker at {marker_path}")
                continue
            for name, sl in (marker.get("outputs") or {}).items():
                agg = outputs.setdefault(name, {
                    # Metadata from the FIRST marker for this output (process-produced). The id is
                    # NOT read from the marker — it is a fresh per-version uuid minted below.
                    "mime_type": sl.get("mime_type"),
                    "dataset_name": sl.get("dataset_name") or name,
                    "files": {},
                    "parts": {},
                })
                # Part keys are distinct per fragment, so these unions never collide. A root
                # fragment contributes `files`; a line fragment contributes `parts` — union both so
                # a (rare) rooted fan-out output still assembles correctly.
                agg["files"].update(sl.get("files") or {})
                agg["parts"].update(sl.get("parts") or {})

        for name, agg in outputs.items():
            dataset_name = agg["dataset_name"]
            # Idempotency on the real per-version key: this version already has an output by this
            # name ⟹ leave it (write-once markers ⟹ already final). The dataset id is NOT part of
            # this check — it is a per-version PK/path only, never a reuse key.
            existing = (await db.execute(select(Dataset).where(
                Dataset.process_version_id == self.id,
                Dataset.dataset_name == dataset_name))).scalar_one_or_none()
            if existing is not None:
                continue
            dataset_id = str(uuid.uuid4())
            info = {
                "id": dataset_id,
                "mime_type": agg["mime_type"],
                "dataset_name": dataset_name,
                "files": agg["files"],
                "parts": agg["parts"],
            }
            info_path = (f"{storage_base}/processes/{process.id}/{self.version}"
                         f"/datasets/{dataset_id}/info.json").split('://', 1)[1]
            with fs.open(info_path, 'w') as fh:
                _json.dump(info, fh, indent=2)
            db.add(Dataset(
                id=dataset_id,
                mime_type=agg["mime_type"],
                process_id=process.id,
                process_name=process.name,
                process_version_id=self.id,
                dataset_name=dataset_name,
                project_id=process.project_id,
                parts={"files": agg["files"], "parts": agg["parts"]},
            ))
            logger.info(f"Assembled store-sourced dataset {dataset_id} ('{dataset_name}') "
                        f"from {len(agg['parts'])} part(s) for v{self.version}")
        await db.commit()

    async def _create_outputs(self, db: AsyncSession, process: "Process", process_version: "ProcessVersion"):
        """Create output dataset records by reading info.json from storage bucket.

        Scans the storage bucket for datasets written by the pod and creates
        database records for each one found by reading their info.json files.

        Args:
            db: Database session
            process: Process object
            process_version: ProcessVersion object
        """
        from backend.models import Dataset
        from backend.services.storage_service import get_storage_base_url, get_fsspec_storage_options
        import fsspec
        import json
        import logging

        logger = logging.getLogger(__name__)

        # Build storage path to scan for datasets
        storage_base = await get_storage_base_url(db, process.project_id)
        datasets_prefix = f"{storage_base}/processes/{process.id}/{process_version.version}/datasets/"

        logger.info(f"Scanning storage for datasets at: {datasets_prefix}")

        # Get fsspec filesystem (backend-side admin credentials)
        storage_options = await get_fsspec_storage_options(db, process.project_id)
        fs = fsspec.filesystem(storage_base.split('://')[0], **storage_options)

        # End the read transaction (storage_base / storage_options resolution) before the storage
        # scan below, so the pooled connection isn't parked across fs.ls / fs.open. The per-dataset
        # writes further down re-open a transaction and commit it. (The fs calls themselves are
        # synchronous — the event-loop-blocking half is a separate plan.)
        await db.commit()

        # Extract bucket and prefix path
        # Format: s3://bucket/processes/{id}/{version}/datasets/
        bucket_and_path = datasets_prefix.split('://', 1)[1]

        # List all directories under datasets/
        # This will give us paths like: bucket/processes/{id}/{version}/datasets/{dataset_id}/
        # A missing prefix just means the process produced no datasets, which is fine — any
        # OTHER error from the scan (a storage/credential failure such as a stale 403) is NOT
        # swallowed: it propagates so the version fails instead of a silent DONE-with-no-outputs
        # (cleanup plan §6.2; CLAUDE.md rule 8). The caller (_handle_job_completion) distinguishes
        # the already-exists idempotency case (IntegrityError) from a genuine failure.
        try:
            items = fs.ls(bucket_and_path, detail=True)
        except FileNotFoundError:
            items = []

        # Filter for directories (dataset IDs)
        dataset_dirs = [item for item in items if item.get('type') == 'directory']

        logger.info(f"Found {len(dataset_dirs)} dataset directories")

        for dir_info in dataset_dirs:
            # Extract dataset_id from path
            # Path format: bucket/processes/{proc_id}/{version}/datasets/{dataset_id}
            dataset_id = dir_info['name'].split('/')[-1]

            # Read info.json from this dataset directory
            info_json_path = f"{dir_info['name']}/info.json"

            # A single dataset dir whose info.json is genuinely missing or corrupt is tolerated
            # (logged + skipped) so one bad dir doesn't lose the rest — these are NARROW,
            # specific conditions, not a blanket catch. Everything else (storage/credential
            # errors, an unexpected manifest shape, …) propagates and fails the version.
            try:
                logger.info(f"Reading info.json for dataset {dataset_id}")
                with fs.open(info_json_path, 'r') as f:
                    info = json.load(f)

                # Extract fields from info.json
                dataset_name = info.get('dataset_name')
                mime_type = info.get('mime_type')

                # Get the parts structure - could be old or new format
                # New format has: files={...}, parts={...}
                # Old format has: ""={...}, part_name={...}
                # We need to store both in the parts column for new format
                parts = info.get('parts', {})
                files = info.get('files')

                # If new format, combine files and parts into one structure
                if files is not None:
                    parts_data = {"files": files, "parts": parts}
                else:
                    parts_data = parts

                logger.info(f"Processing dataset {dataset_id} as '{dataset_name}'")

                # Check if dataset already exists (recovery case) — the real idempotency check:
                # a previous attempt already recorded this row, so skip it (don't re-create).
                stmt = select(Dataset).where(Dataset.id == dataset_id)
                result = await db.execute(stmt)
                existing_dataset = result.scalar_one_or_none()

                if existing_dataset:
                    logger.info(f"Dataset {dataset_id} already exists, skipping")
                    continue

                # Create Dataset record
                dataset = Dataset(
                    id=dataset_id,
                    mime_type=mime_type,
                    process_id=process.id,
                    process_name=process.name,
                    process_version_id=process_version.id,
                    dataset_name=dataset_name,
                    project_id=process.project_id,
                    parts=parts_data
                )

                db.add(dataset)

                logger.info(f"Created dataset record: {dataset_id} -> {dataset_name}")

            except FileNotFoundError:
                error_msg = f"info.json not found for dataset directory: {dataset_id}"
                logger.warning(error_msg)
                await process_version.add_log_entry(db, error_msg)
            except json.JSONDecodeError as e:
                import traceback
                error_msg = f"Failed to parse info.json for dataset {dataset_id}: {str(e)}"
                logger.error(error_msg)
                await process_version.add_log_entry(db, error_msg)
                await process_version.add_log_entry(db, "=== Traceback ===")
                for line in traceback.format_exc().split('\n'):
                    if line.strip():
                        await process_version.add_log_entry(db, line)
                await process_version.add_log_entry(db, "=== End of traceback ===")

        await db.commit()
        logger.info(f"Successfully created dataset records")

        # Check for environment.json (created by create_environment process)
        try:
            env_json_path = f"{storage_base}/processes/{process.id}/environment.json".split('://', 1)[1]
            logger.info(f"Checking for environment.json at: {env_json_path}")

            with fs.open(env_json_path, 'r') as f:
                env_info = json.load(f)

            logger.info(f"Found environment.json, creating environment: {env_info['name']}")

            # Create environment record
            from backend.models import Environment

            environment = Environment(
                name=env_info['name'],
                docker_image=env_info['docker_image'],
                process_id=env_info['process_id'],
                process_types=env_info.get('process_types', {}),
                # Attribution for the admin stats dashboard — inherit the creating process's user.
                created_by=process.created_by,
                # Visibility (docs/plans/project-scoped-public-environments.md): home project from the
                # payload (fall back to the creating process's project), public per the build param,
                # never super-public — that tier is reserved for docker/build.sh bootstrap images.
                project_id=env_info.get('project_id') or process.project_id,
                is_public=env_info.get('is_public', False),
                superpublic=False,
            )

            db.add(environment)
            await db.commit()

            logger.info(f"✓ Environment created: {environment.id} -> {env_info['docker_image']}")
            logger.info(f"  Process types: {list(env_info.get('process_types', {}).keys())}")

        except FileNotFoundError:
            # No environment.json - this is normal for non-create_environment processes
            logger.debug(f"No environment.json found (this is normal for most processes)")
        except Exception as e:
            import traceback
            error_msg = f"Error creating environment from environment.json: {str(e)}"
            logger.error(error_msg, exc_info=True)
            await process_version.add_log_entry(db, error_msg)
            await process_version.add_log_entry(db, "=== Traceback ===")
            for line in traceback.format_exc().split('\n'):
                if line.strip():
                    await process_version.add_log_entry(db, line)
            await process_version.add_log_entry(db, "=== End of traceback ===")
            # Continue without failing the whole process
            pass

        # Check for plugin.json (created by build_frontend_plugin process) — auto-register the
        # built MF remote as a Plugin/PluginVersion, mirroring the environment.json handling above.
        try:
            plugin_json_path = f"{storage_base}/processes/{process.id}/plugin.json".split('://', 1)[1]
            logger.info(f"Checking for plugin.json at: {plugin_json_path}")

            with fs.open(plugin_json_path, 'r') as f:
                plugin_info = json.load(f)

            logger.info(f"Found plugin.json, registering plugin: {plugin_info.get('remote_name')}")

            from backend.services.plugin_registration import register_built_plugin
            await register_built_plugin(db, process, process_version, plugin_info)

        except FileNotFoundError:
            # No plugin.json - normal for non-plugin builds
            logger.debug(f"No plugin.json found (this is normal for most processes)")
        except Exception as e:
            import traceback
            error_msg = f"Error registering plugin from plugin.json: {str(e)}"
            logger.error(error_msg, exc_info=True)
            await process_version.add_log_entry(db, error_msg)
            await process_version.add_log_entry(db, "=== Traceback ===")
            for line in traceback.format_exc().split('\n'):
                if line.strip():
                    await process_version.add_log_entry(db, line)
            await process_version.add_log_entry(db, "=== End of traceback ===")
            # Continue without failing the whole process
            pass


class Batch(Base):
    """A unit of execution: exactly one Kubernetes Job / pod.

    In this plan every version has exactly one batch (batch_index=0) running its single root
    fragment — the degenerate 1:1:1 case (one version → one fragment → one batch → one Job). The
    per-run execution/billing/log fields that used to live on ProcessVersion live here, because a
    batch is one pod and logs are per-pod. The batch's UUID (`id`) is used verbatim as the
    Kubernetes Job name (`k8s_job_name`); identity goes in k8s labels/annotations, not the name
    (see services/job_orchestrator.py).
    """
    __tablename__ = "batches"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    process_version_id = Column(Integer, ForeignKey("process_versions.id", ondelete="CASCADE"), nullable=False, index=True)
    batch_index = Column(Integer, nullable=False, default=0)

    # k8s_job_name == this batch's `id` (the UUID is used verbatim as the Job name). Kept as its
    # own column so the many readers that key by Job name (log retrieval, the Kueue queue view,
    # the orphan sweep/reap) read it directly.
    k8s_job_name = Column(String(255), nullable=True)
    k8s_namespace = Column(String(255), nullable=True)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)

    # SHA-256 hex of the opaque STORAGE_REFRESH_TOKEN injected into this batch's pod (set only for
    # credential_strategy=short-lived; see backend/routers/internal.py). Never store the plaintext
    # token — same hash-and-compare pattern as ApiKey.key_hash.
    refresh_token_hash = Column(String(255), nullable=True)

    # Monitor liveness heartbeat. monitor_job refreshes this on every loop iteration; the orphan
    # sweep (resume_orphaned_monitors) treats a batch of a non-terminal version whose heartbeat is
    # NULL or older than settings.monitor_stale_seconds as having no live monitor, and re-attaches
    # one. See docs/plans/db-monitor-resilience-retry-and-sweep.md.
    last_monitored_at = Column(DateTime, nullable=True)

    # Log retrieval tracking fields (per-pod)
    log_retrieval_state = Column(String(50), nullable=True)  # LogRetrievalState values
    log_last_timestamp = Column(DateTime, nullable=True)  # Last log timestamp retrieved
    log_stream_position = Column(String(255), nullable=True)  # K8s sinceTime for resume
    log_checkpoint = Column(JSON, nullable=True)  # Additional checkpoint data

    version = relationship("ProcessVersion", back_populates="batches")
    fragments = relationship("VersionFragment", back_populates="batch", foreign_keys="VersionFragment.batch_id")

    __table_args__ = (
        UniqueConstraint('process_version_id', 'batch_index', name='uq_batch_version_index'),
    )


class VersionFragment(Base):
    """A unit of identity within a version, addressed by (process_version_id, part_path).

    In this plan `part_path` is always the sentinel `root` — one root fragment per version (the
    whole-dataset, non-fragmented case). The fragment carries its addressing, its derived `state`,
    and a link to the `Batch` it bound to. Content-key / store-location columns are NOT here — they
    land in subplan 05 (fragment reuse). A fragment's state is the frozen outcome of the attempt it
    bound to; ProcessVersion.state is rolled up from the version's fragments (see
    ProcessVersion.update_state).
    """
    __tablename__ = "version_fragments"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    process_version_id = Column(Integer, ForeignKey("process_versions.id", ondelete="CASCADE"), nullable=False, index=True)
    part_path = Column(String(255), nullable=False, default="root")
    state = Column(Enum(ProcessState), default=ProcessState.QUEUED, nullable=False)
    # The batch this fragment bound to. Nullable: a fragment that fails before any batch is launched
    # (e.g. a balance-check rejection) binds to no batch; so does a LINKED or ATTACHED fragment —
    # it runs no pod of this version, so its batch pointer is the OWNING (in-flight or prior) batch
    # for an attach, or None for a link. ondelete SET NULL so reaping/history never orphans the row.
    batch_id = Column(String(36), ForeignKey("batches.id", ondelete="SET NULL"), nullable=True, index=True)

    # --- Content-addressed store binding (subplan 05) ---------------------------------------------
    # content_key: the canonical hash of this fragment's narrowed process-spec document — its entry
    # in the fragment_store. NULL for a legacy (migration) or degenerate whole-dataset "root"
    # fragment, which owns its output directly and is never a link target.
    content_key = Column(String(64), nullable=True, index=True)
    # output_location: WHERE this fragment's commit marker + output live, recorded in place so legacy
    # fragments (processes/{id}/{version}/datasets) and store fragments (fragments/{hash}) are read
    # under ONE path — output discovery asks "is this fragment's marker present at its recorded
    # location". A relative path under the project's storage_base. See fragment-store.md "Migration".
    output_location = Column(String(1024), nullable=True)

    version = relationship("ProcessVersion", back_populates="fragments")
    batch = relationship("Batch", back_populates="fragments", foreign_keys=[batch_id])

    async def save(self, db: AsyncSession, project_id: str = None):
        """Persist this fragment and roll its version's state up.

        The ONLY path that changes a fragment's state must go through here so that
        ProcessVersion.update_state (the single writer of ProcessVersion.state) is always
        invoked from the model layer — the roll-up invariant can't be forgotten at a call site.
        Requires self.version to be loaded (or will be resolved by update_state's own query).
        """
        db.add(self)
        await self.version.update_state(db, project_id)


class FragmentStore(Base):
    """One row per content key — the content-addressed memoization entry (subplan 05).

    A fragment's result is a pure function of its inputs; this table makes that result
    stored once and shared. ``content_key`` (the canonical hash of the narrowed spec doc)
    is the PRIMARY KEY, and that uniqueness IS the compare-and-swap the resolve step relies
    on (decision 4 — NO ``SELECT … FOR UPDATE`` / advisory locks): a same-instant
    double-launch of one key collapses to a single row, the second inserter hits the unique
    violation and ATTACHES instead; storage last-writer-wins on ``info.json`` is the
    correctness backstop.

    ``status`` is the LIVE/mutable roll-up over the entry's attempts, used ONLY to resolve a
    FUTURE version (DONE → link, RUNNING → attach, FAILED/absent → launch). It is distinct
    from a ``VersionFragment``'s FROZEN state: a later version succeeding flips this entry to
    DONE but must NEVER retroactively flip an earlier version's failed fragment (fragment-store.md
    "Two state notions"). The durable DONE fact is the ``fragments/{hash}/info.json`` marker in
    storage, not this column — a dead pod cannot write its own failure, so FAILED is derived
    from (batch terminal, marker absent), never self-reported.

    ``batch_id`` points at the batch currently computing the key (NULL once no batch owns it).
    ``output_location`` is the key-derived store prefix ``fragments/{hash}`` (relative to the
    project storage_base) — so a DONE entry's output is found by a single GET of
    ``{output_location}/info.json``, no DB round-trip to locate the bytes.
    """
    __tablename__ = "fragment_store"

    content_key = Column(String(64), primary_key=True)
    status = Column(Enum(ProcessState), nullable=False)
    batch_id = Column(String(36), ForeignKey("batches.id", ondelete="SET NULL"), nullable=True, index=True)
    output_location = Column(String(1024), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=True)


class ProcessLog(Base):
    __tablename__ = "process_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    process_id = Column(String(255), ForeignKey("processes.id", ondelete="CASCADE"), nullable=False, index=True)
    version = Column(Integer, nullable=False)
    timestamp = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    message = Column(Text, nullable=False)

    # Relationships
    process = relationship("Process", back_populates="logs")

    # Composite index for efficient log retrieval
    __table_args__ = (
        Index('ix_process_log_lookup', 'process_id', 'version', 'timestamp'),
    )

    def to_dict(self):
        """Convert to API response format"""
        return {
            "timestamp": self.timestamp.isoformat(),
            "message": self.message
        }

    @classmethod
    async def add_entry(cls, db: AsyncSession, process_id: str, version: int, message: str):
        """Add a log entry and broadcast to connected clients"""
        from backend.services.websocket_service import ws_manager

        log_entry = cls(
            process_id=process_id,
            version=version,
            timestamp=datetime.utcnow(),
            message=message
        )

        db.add(log_entry)
        await db.commit()

        # Broadcast to connected WebSocket clients
        await ws_manager.broadcast_log(process_id, log_entry.to_dict())
