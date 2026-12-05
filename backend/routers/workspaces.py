import asyncio
import urllib.parse
import uuid
import fsspec
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy import select
from typing import Dict, List, Optional
from pathlib import Path
import json

from backend.database import get_db
from backend.models import Workspace, WorkspaceVersion, Project, ProjectMember, Process, ProcessVersion
from backend.services.auth_service import (
    get_current_user,
    get_current_user_optional,
    require_project_member,
    resolve_project_for_read,
    try_resolve_project_for_read,
    AuthContext,
    ProjectReadAccess,
)
from backend.services.storage_service import get_fsspec_storage_options
from backend.config import settings

# The stats sidecar mime key inside a dataset's `parts["files"]` map. Its JSON body carries
# the dataset's column names — see backend/routers/datasets.py get_dataset for the structure.
_STATS_MIME = "application/vnd.ymerflow.stats+json"

router = APIRouter(prefix="/workspace", tags=["Workspaces"])

# The frontend owns the workspace-layout schema and builds it whole: one full recursive
# JSON Schema document for the entire layout tree, dumped to this file by
# `npm run export-schemas` (see frontend/src/flexout/workspaceSchema.js). The backend never
# constructs schema — the endpoints below only navigate and slice this document. Filename is
# historical (it once held a per-widget map); it now holds the full workspace schema.
WIDGET_SCHEMAS_PATH = Path(__file__).parent.parent / "widget_schemas.json"

# Generic flexout node fields (the envelope + structure), never a widget "param". Used to
# tell, per node def, whether it carries configurable fields (`has_params`).
_ENVELOPE_KEYS = {"id", "widget", "customTitle", "compact", "globalCompact", "children"}


class CreateWorkspaceBody(BaseModel):
    title: str = "Untitled Workspace"
    # Object-typed so the MCP tool schema advertises an object and FastAPI returns
    # 422 (not a silently-stored string) when a caller serializes the layout to JSON.
    layout: dict


class CreateWorkspaceVersionBody(BaseModel):
    layout: dict


def _load_widget_schemas() -> dict:
    """Load the build-time full workspace-schema document, or raise 503 with a fix hint."""
    try:
        with open(WIDGET_SCHEMAS_PATH) as f:
            widget_schemas = json.load(f)
    except FileNotFoundError:
        raise HTTPException(
            status_code=503,
            detail="Widget schema file not found. Run: cd frontend && npm run export-schemas",
        )
    except (json.JSONDecodeError, IOError) as e:
        raise HTTPException(status_code=503, detail=f"Failed to read widget schemas: {e}")

    if not widget_schemas:
        raise HTTPException(
            status_code=503,
            detail="Widget schema file is empty. Run: cd frontend && npm run export-schemas",
        )
    return widget_schemas


# ── Navigation over the frontend's full schema document ──────────────────────────────────
#
# The loaded document is `{"$schema", "title", "$defs": {"<Widget>Node": {...}, ..., "Node":
# {"oneOf": [...]}}, "$ref": "#/$defs/Node"}`. These helpers slice it — they build no schema.


def _node_defs(full_schema: dict) -> dict:
    """The `$defs` map of the full workspace schema (every `<Widget>Node` plus `Node`)."""
    return full_schema.get("$defs", {})


def _widget_names(full_schema: dict) -> list:
    """Widget type names in document order — each `<Widget>Node` key minus its `Node` suffix."""
    return [key[:-4] for key in _node_defs(full_schema) if key != "Node" and key.endswith("Node")]


def _node_def_for(full_schema: dict, widget: str):
    """The `<widget>Node` def, or None if `widget` is unknown."""
    return _node_defs(full_schema).get(f"{widget}Node")


def _node_layout_config(node_def: dict):
    """`(layoutConfig schema or None, node-def $defs)` for a node def.

    The node def's own `$defs` (e.g. gladly's, for PlotView) ride along on the node so a
    sliced response stays self-contained.
    """
    layout_config = (node_def or {}).get("properties", {}).get("layoutConfig")
    return layout_config, (node_def or {}).get("$defs", {})


def _plot_layer_members(layout_config) -> list:
    """The `layers.items.anyOf` union members of a PlotView layoutConfig, or `[]`."""
    return (
        (layout_config or {})
        .get("properties", {})
        .get("layers", {})
        .get("items", {})
        .get("anyOf", [])
    )


def _collapse_plot_layers(layout_config: dict) -> dict:
    """Copy of a PlotView layoutConfig with `layers.items` collapsed to type names.

    The `anyOf` union of ~19 layer types is the bulk of the schema and overflows
    the tool-output limit; callers drill in with `list_plot_layer_types` /
    `get_plot_layer_schema` instead.
    """
    names = [m.get("title") for m in _plot_layer_members(layout_config)]
    collapsed = json.loads(json.dumps(layout_config))  # deep copy
    layers = collapsed.get("properties", {}).get("layers")
    if layers is not None:
        layers["items"] = {
            "type": "object",
            "description": (
                "One layer: an object with a single key naming its type, e.g. "
                '{"ResistivityCurtain": {...params...}}. Call '
                "list_plot_layer_types then get_plot_layer_schema(layer_type=...) "
                "for each type's parameter schema."
            ),
            "layer_types": names,
        }
    return collapsed

_WORKSPACE_LOAD_OPTIONS = (selectinload(Workspace.versions), selectinload(Workspace.project))


async def _reload_workspace_dict(workspace_id: str, db: AsyncSession) -> dict:
    """Re-select a workspace with its versions/project eagerly loaded and serialize it.

    Used after a commit — accessing the lazy `versions`/`project` relationships directly on
    a just-committed instance raises MissingGreenlet under async SQLAlchemy.
    """
    stmt = select(Workspace).options(*_WORKSPACE_LOAD_OPTIONS).where(Workspace.id == workspace_id)
    result = await db.execute(stmt)
    workspace = result.scalar_one()
    return workspace.to_dict(project_name=workspace.project.name if workspace.project else None)


async def _require_workspace_member(workspace_id: str, auth: AuthContext, db: AsyncSession) -> Workspace:
    """Load a workspace and verify the current user is a member of its home project."""
    stmt = select(Workspace).options(*_WORKSPACE_LOAD_OPTIONS).where(Workspace.id == workspace_id)
    result = await db.execute(stmt)
    workspace = result.scalar_one_or_none()
    if not workspace:
        raise HTTPException(status_code=404, detail="Workspace not found")

    if auth.api_key_project_ids is not None and workspace.project_id not in auth.api_key_project_ids:
        raise HTTPException(status_code=403, detail="API key is not scoped to this project")

    stmt = (
        select(Project)
        .join(ProjectMember, ProjectMember.project_id == Project.id)
        .where(Project.id == workspace.project_id, ProjectMember.user_id == auth.user.id)
    )
    result = await db.execute(stmt)
    if not result.scalar_one_or_none():
        raise HTTPException(status_code=403, detail="Not a member of this workspace's project")

    return workspace


async def _can_read_workspace(
    workspace: Workspace,
    project_id: Optional[str],
    auth: Optional[AuthContext],
    db: AsyncSession,
) -> bool:
    """Whether the caller may read `workspace`, allowed if ANY of:

    A. Globally public — `workspace.is_public` (covers superpublic, which implies is_public):
       anyone, including anonymous.
    B. Member — an authenticated caller who is a ProjectMember of the workspace's home project.
    C. Publication-scoped — a `project_id` viewing context was supplied and resolves (as a real
       membership or a publication the caller may read) to the workspace's own home project. This
       is what carries a publication's read access down to the project's private workspaces, for
       both anonymous and logged-in viewers.
    """
    # A. Globally public.
    if workspace.is_public:
        return True

    # B. Member of the workspace's home project.
    if auth is not None:
        stmt = (
            select(Project)
            .join(ProjectMember, ProjectMember.project_id == Project.id)
            .where(Project.id == workspace.project_id, ProjectMember.user_id == auth.user.id)
        )
        if (await db.execute(stmt)).scalar_one_or_none() is not None:
            return True

    # C. Publication-scoped: the viewing context must resolve to this workspace's own project.
    if project_id is not None:
        access = await try_resolve_project_for_read(project_id, auth, db)
        if access is not None and access.project.id == workspace.project_id:
            return True

    return False


@router.get("s", operation_id="list_workspaces")
async def list_workspaces(
    project_id: str,
    access: ProjectReadAccess = Depends(resolve_project_for_read),
    db: AsyncSession = Depends(get_db),
):
    """
    List the workspaces belonging to a project.

    Returns each workspace's metadata and full version history. Use this to discover
    what layouts exist in the project before fetching a specific version.

    `project_id` accepts either a real project id (real membership required) or a read-only
    publication id (readable by whatever audience the publication permits, including anonymous
    when it allows it) — a publication link carries all of its project's workspaces read-only.
    """
    stmt = (
        select(Workspace)
        .options(*_WORKSPACE_LOAD_OPTIONS)
        .where(Workspace.project_id == access.project.id)
    )
    result = await db.execute(stmt)
    workspaces = result.scalars().all()

    # Free the pooled connection before serialize+send (see docs/plans/done/db-pool-commit-before-k8s-io.md).
    await db.commit()

    return [w.to_dict() for w in workspaces]


@router.get("s/public", operation_id="list_public_workspaces")
async def list_public_workspaces(
    auth: Optional[AuthContext] = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
):
    """
    List every workspace that has been marked public, across all projects.

    Anyone — including anonymous (not-logged-in) visitors — can browse this list. It's the
    public gallery backing the workspace search: open a public workspace to view it read-only,
    then fork-on-save (which does require membership) copies it into your own project. Each
    entry includes its home project's name and full version list (so callers can pick a
    specific version to fork rather than always taking the latest).
    """
    stmt = select(Workspace).options(*_WORKSPACE_LOAD_OPTIONS).where(Workspace.is_public == True)  # noqa: E712
    result = await db.execute(stmt)
    workspaces = result.scalars().all()

    # Free the pooled connection before serialize+send (see docs/plans/done/db-pool-commit-before-k8s-io.md).
    await db.commit()

    return [w.to_dict(project_name=w.project.name if w.project else None) for w in workspaces]


@router.get("-schema", operation_id="get_workspace_schema")
async def get_workspace_schema(verbose: bool = Query(False, include_in_schema=False)):
    """
    List the widget types available for a workspace layout.

    A workspace layout is a recursive tree of nodes. Every node is an object with
    `id` (a UUID) and `widget` (a type name from the index below); container
    widgets also carry `children` (an array of nodes) and leaf widgets may carry
    `layoutConfig` (widget-specific parameters). This returns a terse index — one
    short row per widget type plus the node envelope — so you can pick a widget,
    then drill in for its parameter schema:

      1. get_workspace_schema()                    → this widget index
      2. get_widget_schema(widget=...)             → one widget's node/param schema
      3. list_plot_layer_types(widget="PlotView")  → PlotView's layer types
      4. get_plot_layer_schema(widget="PlotView", layer_type=...)  → one layer's params

    `has_params` marks widgets whose node accepts a `layoutConfig`. PlotView is the
    only widget large enough to need the two layer tools above.

    Some layoutConfig fields reference live project data via an `x-format` — to enumerate
    valid values, call the matching completion tool with the project_id: `datasetPath` →
    `complete_dataset_path`, `processVersion` → `complete_process_version_path`, `expression`
    → `complete_column_path`. `current` in those paths is a placeholder for the viewer's
    selected process.

    Returns 503 if widget schemas have not been generated yet — run:
    `cd frontend && npm run export-schemas`
    """
    full_schema = _load_widget_schemas()

    if verbose:
        return full_schema

    defs = _node_defs(full_schema)
    widgets = []
    for widget_name in _widget_names(full_schema):
        node_def = defs[f"{widget_name}Node"]
        props = node_def.get("properties", {})
        row = {
            "widget": widget_name,
            "title": node_def.get("title", widget_name),
            "container": "children" in props,
            # Any property beyond the generic envelope/structure is a configurable param
            # (a layoutConfig, or top-level fields like Grid's rows/cols, splits' size).
            "has_params": bool(set(props) - _ENVELOPE_KEYS),
        }
        description = node_def.get("description")
        if description:
            row["description"] = description
        widgets.append(row)

    return {
        "widgets": widgets,
        "node_envelope": {
            "id": "<uuid>",
            "widget": "<name from widgets[].widget>",
            "children?": "[...nodes]  (container widgets only)",
            "layoutConfig?": "{...}  (leaf widgets where has_params is true)",
        },
    }


@router.get("-schema/widget/{widget}", operation_id="get_widget_schema")
async def get_widget_schema(widget: str):
    """
    Get the node schema for one widget type.

    For a container widget this is the `{id, widget, children}` shape; for a leaf
    widget it is `{id, widget, layoutConfig}` with `layoutConfig` being that
    widget's parameter schema. PlotView is special: its response gives the
    top-level layoutConfig shape but collapses its `layers` union to the list of
    layer-type names — enumerate them with list_plot_layer_types and fetch each
    layer's parameters with get_plot_layer_schema.

    A field marked `x-format` references live project data — enumerate valid values with the
    matching completion tool (pass the project_id): `datasetPath` → `complete_dataset_path`,
    `processVersion` → `complete_process_version_path`, `expression` → `complete_column_path`
    (PlotView's `layoutConfig.transforms` use `expression`). `current` is a placeholder for
    the viewer's selected process.
    """
    full_schema = _load_widget_schemas()

    node_def = _node_def_for(full_schema, widget)
    if node_def is None:
        raise HTTPException(
            status_code=404,
            detail=f"Unknown widget '{widget}'. Call get_workspace_schema for the widget index.",
        )

    # PlotView's layers union overflows the tool-output limit — collapse it to a type-name
    # list (the node def is freshly loaded per request, so this mutation is local).
    layout_config = node_def.get("properties", {}).get("layoutConfig")
    if widget == "PlotView" and layout_config is not None:
        node_def["properties"]["layoutConfig"] = _collapse_plot_layers(layout_config)
    return node_def


@router.get("-schema/widget/{widget}/layer", operation_id="list_plot_layer_types")
async def list_plot_layer_types(widget: str):
    """
    List the layer types available for a plotting widget (PlotView).

    Returns one short row per layer type. Non-plot widgets have no layers and
    return an empty list. Follow with get_plot_layer_schema for a layer's params.
    """
    full_schema = _load_widget_schemas()

    node_def = _node_def_for(full_schema, widget)
    if node_def is None:
        raise HTTPException(
            status_code=404,
            detail=f"Unknown widget '{widget}'. Call get_workspace_schema for the widget index.",
        )

    layout_config, _ = _node_layout_config(node_def)
    rows = []
    for member in _plot_layer_members(layout_config):
        layer_type = member.get("title")
        inner = member.get("properties", {}).get(layer_type, {})
        rows.append({
            "layer_type": layer_type,
            "title": layer_type,
            "description": inner.get("description", ""),
        })
    return rows


@router.get("-schema/widget/{widget}/layer/{layer_type}", operation_id="get_plot_layer_schema")
async def get_plot_layer_schema(widget: str, layer_type: str):
    """
    Get the parameter schema for one layer type of a plotting widget.

    A layer is an object with a single key naming its type — e.g.
    `{"ResistivityCurtain": {...these params...}}`. Returns that inner parameter
    schema (with any `$defs` it references).

    Layer params often carry an `x-format` referencing live project data (e.g.
    `ResistivityCurtain.dataset` is `x-format: datasetPath`) — enumerate valid values with the
    matching completion tool (pass the project_id): `datasetPath` → `complete_dataset_path`,
    `processVersion` → `complete_process_version_path`, `expression` → `complete_column_path`.
    `current` is a placeholder for the viewer's selected process.
    """
    full_schema = _load_widget_schemas()

    node_def = _node_def_for(full_schema, widget)
    if node_def is None:
        raise HTTPException(
            status_code=404,
            detail=f"Unknown widget '{widget}'. Call get_workspace_schema for the widget index.",
        )

    layout_config, defs = _node_layout_config(node_def)
    members = _plot_layer_members(layout_config)
    member = next((m for m in members if m.get("title") == layer_type), None)
    if member is None:
        available = [m.get("title") for m in members]
        raise HTTPException(
            status_code=404,
            detail=f"Unknown layer type '{layer_type}' for widget '{widget}'. Available: {available}",
        )

    param_schema = dict(member.get("properties", {}).get(layer_type, {}))
    param_schema.setdefault("title", layer_type)
    if defs:
        param_schema["$defs"] = defs
    return param_schema


# ── Layout-path completion (Python peer of DatasetColumnCombobox.buildOptions) ───────────────
#
# Three workspace-layout string fields carry an `x-format` that the frontend turns into a
# live-data combobox; these endpoints are the headless/MCP equivalent, so an agent building a
# layoutConfig can enumerate valid dotted paths instead of reverse-engineering the React
# component. The grammar stays authoritative here on the server:
#
#   x-format: processVersion  →  complete_process_version_path  →  "current", "<proc>.<ver>"
#   x-format: datasetPath     →  complete_dataset_path          →  "current.<ds>", "<proc>.<ver>.<ds>"
#   x-format: expression      →  complete_column_path           →  "current.<ds>.<col>", "<proc>.<ver>.<ds>.<col>"
#
# `current` is a runtime placeholder — "whichever process/version the viewer has selected."
# The server has no such selection, so `current.*` completions are derived from a concrete
# process (see `example_process_id`) or, by default, the union across the whole project.
#
# Path segments are dot-joined, so any literal '.' in a process or dataset name is encoded to
# ',' (see `_encode_seg`) to keep each name a single dot-free segment — e.g. a process named
# "INV (ar 1.0)" appears as "INV (ar 1,0)" in every path. Version numbers and column names keep
# their real dots. These encoded strings are stored verbatim in workspace layout configs; the
# frontend resolves them the same way, so completions and stored paths stay byte-for-byte in
# sync. Use the returned values as-is; do not hand-write a path with a raw '.' inside a name.


async def _load_project_processes(project_id: str, db: AsyncSession) -> List[Process]:
    """Load a project's processes with versions → datasets eagerly loaded.

    Enough for every completion tool: fully-qualified paths come from
    version/dataset names, and column mode reads each dataset's stats sidecar.
    """
    stmt = (
        select(Process)
        .options(selectinload(Process.versions).selectinload(ProcessVersion.datasets))
        .where(Process.project_id == project_id)
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


def _encode_seg(s: str) -> str:
    """Encode a single procName/datasetName segment for a dot-joined path.

    Dataset paths are dot-joined (`<proc>.<ver>.<ds>[.<col…>]`) and every consumer
    (frontend and gladly's Data._resolve) splits on '.' positionally, so a literal dot
    inside a name segment mis-segments the path. Replacing '.' with ',' keeps each name
    a single dot-free segment. MUST stay byte-for-byte identical to the frontend's
    `encodeSeg` (frontend/src/datamodel/datasetPath.js) — these paths are stored in
    workspace layout configs and resolved there. Only name segments are encoded;
    version numbers and the column tail keep their real dots.
    """
    return str(s).replace(".", ",")


def _matches(path: str, prefix_lower: str) -> bool:
    """The same case-insensitive substring filter the UI combobox applies."""
    return not prefix_lower or prefix_lower in path.lower()


def _sorted_versions(process: Process) -> List[ProcessVersion]:
    return sorted(process.versions, key=lambda v: v.version)


def _resolve_example_version(
    processes: List[Process], example_process_id: str, version: Optional[int]
) -> ProcessVersion:
    """Resolve `example_process_id` (+ optional version) to a concrete ProcessVersion whose
    outputs stand in for `current.*`. Raises 404 if the process/version isn't in the project."""
    process = next((p for p in processes if p.id == example_process_id), None)
    if process is None:
        raise HTTPException(
            status_code=404,
            detail=f"example_process_id '{example_process_id}' not found in this project",
        )
    versions = _sorted_versions(process)
    if version is not None:
        pv = next((v for v in versions if v.version == version), None)
    else:
        pv = versions[-1] if versions else None
    if pv is None:
        raise HTTPException(status_code=404, detail="Process version not found")
    return pv


def _current_dataset_names(
    processes: List[Process], example_process_id: Optional[str], version: Optional[int]
) -> List[str]:
    """Dataset names that back the `current.*` completions.

    With `example_process_id`, these are that process version's own output dataset names
    ("if the viewer selects a process shaped like this one"). Without it, the union of all
    distinct dataset names across the project (broad, still useful with zero args).
    """
    if example_process_id is not None:
        pv = _resolve_example_version(processes, example_process_id, version)
        return list(dict.fromkeys(ds.dataset_name for ds in pv.datasets))
    names = {}
    for process in processes:
        for ver in process.versions:
            for ds in ver.datasets:
                names[ds.dataset_name] = None
    return list(names.keys())


def _current_datasets(
    processes: List[Process], example_process_id: Optional[str], version: Optional[int]
):
    """`(dataset_name, Dataset)` pairs backing `current.*` for column completion.

    With `example_process_id`, the example version's datasets. Without it, one
    representative Dataset per distinct name (the last one seen), so each `current.<ds>`
    still resolves to a real stats sidecar to read columns from.
    """
    if example_process_id is not None:
        pv = _resolve_example_version(processes, example_process_id, version)
        return [(ds.dataset_name, ds) for ds in pv.datasets]
    by_name = {}
    for process in processes:
        for ver in process.versions:
            for ds in ver.datasets:
                by_name[ds.dataset_name] = ds
    return list(by_name.items())


def _dataset_stats_url(dataset) -> Optional[str]:
    """The raw storage URL of a dataset's stats sidecar, or None if it has none.

    Uses `dataset.parts` untranslated (storage URLs) since we read it backend-side with the
    project's admin fsspec kwargs. Only the new parts format (`{"files": {...}}`) carries stats.
    """
    parts = dataset.parts or {}
    files = parts.get("files")
    if isinstance(files, dict):
        return files.get(_STATS_MIME)
    return None


async def _dataset_columns(dataset, storage_options: dict) -> List[str]:
    """Column names for a dataset, read from its stats sidecar.

    Mirrors the JS combobox's notion of "columns": XYZ → `flightlines` + `layer_data` keys,
    MAG → `columns` keys, grid → `variables` keys (see get_dataset for the sidecar schema).
    A dataset with no stats sidecar (e.g. old-format) yields no columns.
    """
    stats_url = _dataset_stats_url(dataset)
    if not stats_url:
        return []

    def _read():
        with fsspec.open(stats_url, "r", **storage_options) as f:
            return json.load(f)

    try:
        stats = await asyncio.to_thread(_read)
    except FileNotFoundError:
        return []

    cols: List[str] = []
    for key in ("flightlines", "layer_data", "columns", "variables"):
        section = stats.get(key)
        if isinstance(section, dict):
            cols.extend(section.keys())
    return cols


def _stats_relevant(ds_path: str, prefix_lower: str) -> bool:
    """Whether a dataset's stats are worth reading given `prefix` (the lazy-fetch guard).

    A column path is `<ds_path>.<col>`. It can match `prefix` only if the dataset path is
    compatible with the typed prefix — either the prefix falls within the dataset path
    (`prefix ⊆ ds_path`, so every column qualifies) or the dataset path is a leading chunk of
    what's been typed (`ds_path ⊆ prefix`, the mid-type `current.smooth_model.rh` case). An
    unrelated prefix skips the dataset, so a narrow prefix doesn't fan out across the project.
    """
    if not prefix_lower:
        return True
    dl = ds_path.lower()
    return prefix_lower in dl or dl in prefix_lower


# ── Process-graph walk (mirrors frontend/src/datamodel/processRef.js) ─────────────
# References may walk the process dependency graph: a process path (base + input-descend
# steps) followed by a terminal dataset. These helpers resolve an encoded segment list
# against the loaded processes exactly as the frontend resolver does, so the completion
# tools offer the same two-hop walk continuations the live combobox builds client-side.
# See docs/plans/plotview-dataset-path-graph-walk.md.

def _is_done(pv) -> bool:
    return getattr(pv.state, "value", pv.state) == "done"


def _pv_map(processes: List[Process]) -> Dict[tuple, ProcessVersion]:
    """(process_id, version) → ProcessVersion for the whole project."""
    return {(p.id, v.version): v for p in processes for v in p.versions}


def _pv_inputs(pv: ProcessVersion):
    """[(encoded target_param_name, dependency)] — deduped first-wins, as the Flow view
    dedupes a node's input handles."""
    seen = {}
    for dep in (pv.dependencies or []):
        seg = _encode_seg(dep["target_param_name"])
        if seg not in seen:
            seen[seg] = dep
    return list(seen.items())


def _pv_dataset_by_name(pv: ProcessVersion) -> Dict[str, object]:
    return {ds.dataset_name: ds for ds in pv.datasets}


def _producer(pv_map, dep):
    """The done producing version a dependency points at, or None (missing / not done)."""
    pv = pv_map.get((dep["source_process_id"], dep["source_process_version"]))
    return pv if pv is not None and _is_done(pv) else None


def _resolve_base(segments, processes, pv_map, example_pv):
    """Consume the base: "current" (→ example_pv, 1 segment) or "<proc>.<ver>" (2). Returns
    (ProcessVersion, next_index) or None."""
    if segments[0] == "current":
        return (example_pv, 1) if example_pv is not None else None
    if len(segments) < 2:
        return None
    proc = next((p for p in processes if _encode_seg(p.name) == segments[0]), None)
    if proc is None:
        return None
    try:
        ver = int(segments[1])
    except (ValueError, TypeError):
        return None
    pv = pv_map.get((proc.id, ver))
    return (pv, 2) if pv is not None else None


def _resolve_process_path(segments, processes, pv_map, example_pv):
    """Resolve a process path (base + input-descend steps, done-only) to its version, or None.
    An output segment or a dangling non-input segment makes the value not a process path."""
    base = _resolve_base(segments, processes, pv_map, example_pv)
    if base is None:
        return None
    pv, i = base
    while i < len(segments):
        seg = segments[i]
        if any(_encode_seg(ds.dataset_name) == seg for ds in pv.datasets):
            return None  # output namespace wins; an output can't be descended through
        dep = dict(_pv_inputs(pv)).get(seg)
        if dep is None:
            return None
        prod = _producer(pv_map, dep)
        if prod is None:
            return None
        pv = prod
        i += 1
    return pv


def _anchor_prefix(prefix: str):
    """The committed prefix (everything up to the last '.'), or '' when none is typed."""
    return prefix.rsplit(".", 1)[0] if "." in prefix else ""


def _walk_process_paths(anchor, pv, pv_map):
    """Two-hop input continuations from `pv`, rendered under `anchor`: anchor.<in> and
    anchor.<in>.<in2> for each descendable (done) input."""
    out = []
    for seg, dep in _pv_inputs(pv):
        prod = _producer(pv_map, dep)
        if prod is None:
            continue
        p1 = f"{anchor}.{seg}"
        out.append(p1)
        for seg2, dep2 in _pv_inputs(prod):
            if _producer(pv_map, dep2) is not None:
                out.append(f"{p1}.{seg2}")
    return out


def _walk_dataset_terminals(anchor, pv, pv_map):
    """Two-hop terminal datasets reachable from `pv` as (path, dataset): its outputs and inputs
    (hop 1), and, under each descendable input, that producer's outputs and inputs (hop 2).
    `dataset` is the backing Dataset (for column reads), or None when the upstream row is gone."""
    out = []
    for ds in pv.datasets:
        out.append((f"{anchor}.{_encode_seg(ds.dataset_name)}", ds))
    for seg, dep in _pv_inputs(pv):
        prod = _producer(pv_map, dep)
        if prod is None:
            continue
        in_path = f"{anchor}.{seg}"
        out.append((in_path, _pv_dataset_by_name(prod).get(dep["source_dataset_name"])))
        for ds2 in prod.datasets:
            out.append((f"{in_path}.{_encode_seg(ds2.dataset_name)}", ds2))
        for seg2, dep2 in _pv_inputs(prod):
            prod2 = _producer(pv_map, dep2)
            if prod2 is not None:
                out.append((f"{in_path}.{seg2}", _pv_dataset_by_name(prod2).get(dep2["source_dataset_name"])))
    return out


def _example_pv_or_none(processes, example_process_id, version):
    """The concrete version standing in for `current` in a walk, or None when no example is given
    (then only explicit <proc>.<ver> bases are walkable)."""
    return _resolve_example_version(processes, example_process_id, version) if example_process_id is not None else None


_EXAMPLE_PROCESS_DESC = (
    "Optional process id whose outputs stand in for the `current` placeholder — pass one to "
    "make `current.*` mean 'if the viewer selects a process shaped like this one'. When "
    "omitted, `current.*` is the union across the whole project."
)
_EXAMPLE_VERSION_DESC = "Version of `example_process_id` to use for `current.*`; defaults to its latest."
_PREFIX_DESC = "Case-insensitive substring filter applied to each candidate path (as the UI combobox does)."


@router.get("-schema/complete/process-version", operation_id="complete_process_version_path")
async def complete_process_version_path(
    prefix: str = Query("", description=_PREFIX_DESC),
    example_process_id: Optional[str] = Query(None, description=_EXAMPLE_PROCESS_DESC),
    version: Optional[int] = Query(None, description=_EXAMPLE_VERSION_DESC),
    project: Project = Depends(require_project_member),
    db: AsyncSession = Depends(get_db),
) -> List[str]:
    """Enumerate valid values for a workspace-layout field marked `x-format: processVersion`.

    Returns the bare `current` placeholder and every `<processName>.<version>` in the project,
    plus — when the committed prefix resolves to a version — the two-hop input continuations that
    walk the process graph (`<prefix>.<input>` and `<prefix>.<input>.<input2>`), where an input
    is the dataset fed into that version. Walking from `current` needs `example_process_id`
    (+ `version`) as the concrete anchor; without it only explicit `<proc>.<ver>` bases are walked.
    """
    prefix_lower = prefix.lower()
    processes = await _load_project_processes(project.id, db)
    example_pv = _example_pv_or_none(processes, example_process_id, version)

    # Free the pooled connection before serialize+send (see docs/plans/done/db-pool-commit-before-k8s-io.md).
    await db.commit()

    out: List[str] = []
    if _matches("current", prefix_lower):
        out.append("current")
    for process in processes:
        for ver in _sorted_versions(process):
            path = f"{_encode_seg(process.name)}.{ver.version}"
            if _matches(path, prefix_lower):
                out.append(path)

    pv_map = _pv_map(processes)
    anchor = _anchor_prefix(prefix)
    anchor_pv = _resolve_process_path(anchor.split("."), processes, pv_map, example_pv) if anchor else None
    if anchor_pv is not None:
        seen = set(out)
        for path in _walk_process_paths(anchor, anchor_pv, pv_map):
            if path not in seen and _matches(path, prefix_lower):
                seen.add(path)
                out.append(path)
    return out


@router.get("-schema/complete/dataset-path", operation_id="complete_dataset_path")
async def complete_dataset_path(
    prefix: str = Query("", description=_PREFIX_DESC),
    example_process_id: Optional[str] = Query(None, description=_EXAMPLE_PROCESS_DESC),
    version: Optional[int] = Query(None, description=_EXAMPLE_VERSION_DESC),
    project: Project = Depends(require_project_member),
    db: AsyncSession = Depends(get_db),
) -> List[str]:
    """Enumerate valid values for a workspace-layout field marked `x-format: datasetPath`.

    Returns `current.<datasetName>` entries plus every fully-qualified
    `<processName>.<version>.<datasetName>`. The `current.*` set comes from
    `example_process_id`'s outputs when given, else the union of distinct dataset names across
    the project (see `example_process_id`). Fully-qualified entries never depend on it.

    When the committed prefix resolves to a version, also offers that version's two-hop graph
    walk: its outputs and inputs (`<prefix>.<output>`, `<prefix>.<input>`) and, under each
    descendable input, the producer's outputs and inputs. An input terminal resolves to the
    upstream source dataset it was fed from.
    """
    prefix_lower = prefix.lower()
    processes = await _load_project_processes(project.id, db)
    example_pv = _example_pv_or_none(processes, example_process_id, version)

    # Free the pooled connection before serialize+send (see docs/plans/done/db-pool-commit-before-k8s-io.md).
    await db.commit()

    out: List[str] = []
    for ds_name in _current_dataset_names(processes, example_process_id, version):
        path = f"current.{_encode_seg(ds_name)}"
        if _matches(path, prefix_lower):
            out.append(path)
    for process in processes:
        for ver in _sorted_versions(process):
            for ds in ver.datasets:
                path = f"{_encode_seg(process.name)}.{ver.version}.{_encode_seg(ds.dataset_name)}"
                if _matches(path, prefix_lower):
                    out.append(path)

    pv_map = _pv_map(processes)
    anchor = _anchor_prefix(prefix)
    anchor_pv = _resolve_process_path(anchor.split("."), processes, pv_map, example_pv) if anchor else None
    if anchor_pv is not None:
        seen = set(out)
        for path, _ds in _walk_dataset_terminals(anchor, anchor_pv, pv_map):
            if path not in seen and _matches(path, prefix_lower):
                seen.add(path)
                out.append(path)
    return out


@router.get("-schema/complete/column-path", operation_id="complete_column_path")
async def complete_column_path(
    prefix: str = Query("", description=_PREFIX_DESC),
    example_process_id: Optional[str] = Query(None, description=_EXAMPLE_PROCESS_DESC),
    version: Optional[int] = Query(None, description=_EXAMPLE_VERSION_DESC),
    project: Project = Depends(require_project_member),
    db: AsyncSession = Depends(get_db),
) -> List[str]:
    """Enumerate valid values for a workspace-layout field marked `x-format: expression`.

    Returns `current.<datasetName>.<column>` and `<processName>.<version>.<datasetName>.<column>`
    entries. Column names come from each dataset's stats sidecar (XYZ flightlines + layer_data,
    MAG columns, grid variables). The `current.*` set follows `example_process_id` as in
    `complete_dataset_path`. When the committed prefix resolves to a version, columns are also
    offered for the two-hop graph-walk dataset paths (outputs/inputs, and the producer's beneath
    each descendable input). Sidecars are read lazily — only for datasets whose path is
    compatible with `prefix` — so a narrow prefix stays cheap.
    """
    prefix_lower = prefix.lower()
    processes = await _load_project_processes(project.id, db)
    example_pv = _example_pv_or_none(processes, example_process_id, version)
    storage_options = await get_fsspec_storage_options(db, project.id)

    # End the read transaction before the per-dataset stats-sidecar reads below (a loop of blocking
    # storage reads). _load_project_processes eager-loads versions→datasets, so the processes stay
    # fully readable after commit() under expire_on_commit=False, and the loop emits no SQL. See
    # docs/plans/done/db-pool-commit-before-k8s-io.md.
    await db.commit()

    out: List[str] = []
    seen = set()

    async def _emit_columns(ds_path, ds):
        """Append `<ds_path>.<col>` for each column of `ds` (lazily, guarded by _stats_relevant)."""
        if ds is None or not _stats_relevant(ds_path, prefix_lower):
            return
        for col in await _dataset_columns(ds, storage_options):
            path = f"{ds_path}.{col}"
            if path not in seen and _matches(path, prefix_lower):
                seen.add(path)
                out.append(path)

    for ds_name, ds in _current_datasets(processes, example_process_id, version):
        await _emit_columns(f"current.{_encode_seg(ds_name)}", ds)

    for process in processes:
        for ver in _sorted_versions(process):
            for ds in ver.datasets:
                await _emit_columns(f"{_encode_seg(process.name)}.{ver.version}.{_encode_seg(ds.dataset_name)}", ds)

    pv_map = _pv_map(processes)
    anchor = _anchor_prefix(prefix)
    anchor_pv = _resolve_process_path(anchor.split("."), processes, pv_map, example_pv) if anchor else None
    if anchor_pv is not None:
        for ds_path, ds in _walk_dataset_terminals(anchor, anchor_pv, pv_map):
            await _emit_columns(ds_path, ds)
    return out


@router.get("/app-url", operation_id="get_app_url")
def get_app_url(
    workspace_id: str,
    project_id: Optional[str] = None,
    process_id: Optional[str] = None,
    version: Optional[int] = None,
    part: Optional[str] = None,
    sounding: Optional[int] = None,
) -> dict:
    """
    Build a URL that opens the app with the specified state pre-selected.

    All parameters after `workspace_id` are optional — omit trailing ones to link at a
    coarser level (e.g. workspace only, or workspace + project + process with no sounding).
    Returns `{"url": "https://..."}` — a URL the user can click to land in the exact view.
    """
    path = f"/app/w/{workspace_id}"
    if project_id:
        path += f"/p/{project_id}"
    if process_id:
        path += f"/pr/{process_id}"
    if version is not None:
        path += f"/v/{version}"
    if part:
        path += f"/part/{urllib.parse.quote(part, safe='')}"
    if sounding is not None:
        path += f"/s/{sounding}"
    return {"url": f"{settings.frontend_base_url}{path}"}


@router.get("/{workspace_id}", operation_id="get_workspace")
async def get_workspace(
    workspace_id: str,
    project_id: Optional[str] = None,
    auth: Optional[AuthContext] = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
):
    """
    Get a workspace, including its full version history.

    Returns 404 unless the workspace is readable by the caller — it is public, the caller is a
    member of its home project, or a `project_id` viewing context (a real project id or a
    publication id) was supplied that resolves to the workspace's own home project. The optional
    `project_id` carries the current viewing context so a publication link (anonymous or
    logged-in) can read the project's non-public workspaces. Each entry in `versions` holds a
    recursive JSON layout tree with `id`, `widget`, optional `children`, and widget-specific
    `layoutConfig` — call `get_workspace_schema` first to understand valid node structures and
    widget types.
    """
    stmt = select(Workspace).options(*_WORKSPACE_LOAD_OPTIONS).where(Workspace.id == workspace_id)
    result = await db.execute(stmt)
    workspace = result.scalar_one_or_none()

    if not workspace:
        raise HTTPException(status_code=404, detail="Workspace not found")

    if not await _can_read_workspace(workspace, project_id, auth, db):
        raise HTTPException(status_code=404, detail="Workspace not found")

    # Free the pooled connection before serialize+send (see docs/plans/done/db-pool-commit-before-k8s-io.md).
    await db.commit()

    return workspace.to_dict(project_name=workspace.project.name if workspace.project else None)


@router.post("", operation_id="create_workspace")
async def create_workspace(
    body: CreateWorkspaceBody,
    project_id: str,
    project: Project = Depends(require_project_member),
    auth: AuthContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Create a new workspace in a project, with an initial version-1 layout.

    `layout` is a JSON object (a node tree), NOT a JSON string — pass it as an
    object. Discover valid widget types with `get_workspace_schema`, then drill in
    with `get_widget_schema` (and, for PlotView, `list_plot_layer_types` /
    `get_plot_layer_schema`) before constructing the layout.

    When a layoutConfig field carries an `x-format`, enumerate valid values with the matching
    completion tool (pass the project_id): `datasetPath` → `complete_dataset_path`,
    `processVersion` → `complete_process_version_path`, `expression` → `complete_column_path`.
    `current` in those paths is a placeholder for the viewer's selected process.

    Returns the created workspace including its generated `id`.
    """
    # Defensive: even though `layout` is typed as an object, guard any future
    # untyped path from reintroducing the string-stored-as-JSON footgun.
    if not isinstance(body.layout, dict):
        raise HTTPException(status_code=400, detail="layout must be a JSON object, not a string or array")

    ws = Workspace(
        id=str(uuid.uuid4()),
        title=body.title,
        project_id=project_id,
        created_by=auth.user.id,
    )
    db.add(ws)
    ws.versions.append(WorkspaceVersion(version=1, layout=body.layout, created_by=auth.user.id))

    await db.commit()

    return await _reload_workspace_dict(ws.id, db)


@router.post("/{workspace_id}/versions", operation_id="create_workspace_version")
async def create_workspace_version(
    workspace_id: str,
    body: CreateWorkspaceVersionBody,
    auth: AuthContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Save a new version of an existing workspace's layout.

    `layout` is a JSON object (a node tree), NOT a JSON string. Unlike
    create_workspace, this never overwrites — it appends the next version number
    so prior layouts stay browsable. Any member of the workspace's home project
    may add a version, whether or not the workspace is public.
    """
    workspace = await _require_workspace_member(workspace_id, auth, db)

    if not isinstance(body.layout, dict):
        raise HTTPException(status_code=400, detail="layout must be a JSON object, not a string or array")

    next_version = max((v.version for v in workspace.versions), default=0) + 1
    workspace.versions.append(WorkspaceVersion(version=next_version, layout=body.layout, created_by=auth.user.id))

    await db.commit()

    return await _reload_workspace_dict(workspace.id, db)


@router.patch("/{workspace_id}", operation_id="update_workspace")
async def update_workspace(
    workspace_id: str,
    body: Dict,
    auth: AuthContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Rename a workspace and/or toggle its public/superpublic status.

    Any member of the workspace's home project may publish/unpublish it (public tier).
    Only site admins may set it superpublic (listed directly in the toolbar dropdown).
    Setting superpublic=true always also sets is_public=true.
    """
    workspace = await _require_workspace_member(workspace_id, auth, db)

    if "title" in body:
        workspace.title = body["title"]
    if "superpublic" in body:
        if not auth.user.is_admin:
            raise HTTPException(status_code=403, detail="Admin access required")
        workspace.superpublic = bool(body["superpublic"])
        if workspace.superpublic:
            workspace.is_public = True
    if "is_public" in body and not workspace.superpublic:
        workspace.is_public = bool(body["is_public"])

    await db.commit()

    return await _reload_workspace_dict(workspace.id, db)


@router.post("/{workspace_id}/fork", operation_id="fork_workspace")
async def fork_workspace(
    workspace_id: str,
    body: Dict,
    project_id: str,
    project: Project = Depends(require_project_member),
    auth: AuthContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Copy a version of a public workspace into your own project as a new, independent workspace.

    This is a snapshot copy, not a live reference: the fork starts its own version-1
    history and never changes when the source workspace is edited afterward, and
    editing the fork never affects the source. `version` defaults to the source
    workspace's latest version if omitted.
    """
    stmt = select(Workspace).options(*_WORKSPACE_LOAD_OPTIONS).where(Workspace.id == workspace_id)
    result = await db.execute(stmt)
    source = result.scalar_one_or_none()

    if not source or not source.is_public:
        raise HTTPException(status_code=404, detail="Workspace not found")

    requested_version = body.get("version")
    if requested_version is not None:
        source_version = next((v for v in source.versions if v.version == requested_version), None)
    else:
        source_version = max(source.versions, key=lambda v: v.version, default=None)

    if not source_version:
        raise HTTPException(status_code=404, detail="Workspace version not found")

    fork = Workspace(
        id=str(uuid.uuid4()),
        title=source.title,
        project_id=project_id,
        is_public=False,
        forked_from_workspace_id=source.id,
        forked_from_version=source_version.version,
        created_by=auth.user.id,
    )
    db.add(fork)
    fork.versions.append(WorkspaceVersion(version=1, layout=source_version.layout, created_by=auth.user.id))

    await db.commit()

    return await _reload_workspace_dict(fork.id, db)


@router.delete("/{workspace_id}", include_in_schema=False)
async def delete_workspace(
    workspace_id: str,
    auth: AuthContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete workspace (cannot delete 'default')"""
    if workspace_id == "default":
        raise HTTPException(status_code=400, detail="Cannot delete default workspace")

    workspace = await _require_workspace_member(workspace_id, auth, db)

    await db.delete(workspace)
    await db.commit()

    return {"message": "Workspace deleted successfully"}
