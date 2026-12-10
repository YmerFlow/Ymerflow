import validator from "@rjsf/validator-ajv8";
import React, { useEffect, useState, useContext, useMemo } from "react";
import { Modal, Button, Card } from 'react-bootstrap';
import { CustomForm } from '../jsoneditor';
import { ProcessContext } from '../ProcessContext';
import { useEnvironmentProcessTypes, useCreateProcess, useAvailableClusters, useCancelProcess, useAddVersionTag, useProjectTags } from "../datamodel/useQueries";
import { getProcessVersion, getLatestVersion, getLatestProcessType } from '../datamodel/api';
import { LayoutContext } from '../flexout/LayoutContext';
import { AuthContext } from '../AuthContext';
import TagSelector from './FlowView/TagSelector';
import ProcessTypeSelect, { typeTitle } from './ProcessTypeSelect';
import ProcessDefaultSelect from './ProcessDefaultSelect';
import ProcessCodeModal from './ProcessCodeModal';
import EnvironmentSelect from './EnvironmentSelect';
import { hooks } from '../plugins/hooks';
import { useDatasetDrop } from '../dnd/datasetDnd';
import { useDatasetLookup } from '../dnd/useDroppedDataset';
import DatasetDropMenu from '../dnd/DatasetDropMenu';
import { compatibleProcessTypes } from './ProcessEditor.datasetDrop';

function useActivateProcessLog() {
  const { findWidgetPaths, activatePath } = useContext(LayoutContext);
  return () => {
    const paths = findWidgetPaths('ProcessLog');
    if (paths.length > 0) activatePath(paths[0]);
  };
}

const cleanFormData = (data) => {
  if (!data) return data;
  const clean = (obj) => {
    if (Array.isArray(obj)) return obj.map(clean);
    if (obj && typeof obj === 'object') {
      const cleaned = {};
      for (const [key, value] of Object.entries(obj)) {
        if (value !== undefined && value !== null) cleaned[key] = clean(value);
      }
      return cleaned;
    }
    return obj;
  };
  return clean(data);
};

// Resolve a {id?, name?, ...} reference (as it appears in the "edit as code" YAML) against a
// loaded list of rows: by id if an id is present, else by name. Extra fields on the reference
// (e.g. a cluster's read-only max_cpu_cores) are ignored — only id/name drive the lookup.
const resolveRow = (rows, ref) => {
  if (!ref || !rows) return null;
  if (ref.id != null) {
    const byId = rows.find(r => r.id === ref.id);
    if (byId) return byId;
  }
  if (ref.name != null) {
    const byName = rows.find(r => r.name === ref.name);
    if (byName) return byName;
  }
  return null;
};

// The environments list from the backend is unordered, so "newest" is derived
// from created_at. Returns the id of the most recently created environment, or
// null if the list is empty.
const newestEnvironmentId = (environments) => {
  if (!environments || environments.length === 0) return null;
  const latest = environments.reduce(
    (a, b) => (new Date(b.created_at) > new Date(a.created_at) ? b : a)
  );
  return latest.id;
};

export default function ProcessEditor() {
  const {
    processes, activeProcess, setActiveProcess, invalidateProject,
    environments, environmentsLoading, currentProject,
    newProcessToken, newProcessDefaults
  } = useContext(ProcessContext);
  const { user } = useContext(AuthContext);
  const activateProcessLog = useActivateProcessLog();

  const process = activeProcess ? processes.find(p => p.id === activeProcess.processId) : null;
  const versionObj = process ? getProcessVersion(process, activeProcess.version) : null;
  const isExisting = !!process && !!versionObj;

  const [processName, setProcessName] = useState("");
  const [localEnvironment, setLocalEnvironment] = useState(newestEnvironmentId(environments) || null);
  const [localType, setLocalType] = useState(null);
  const [formData, setFormData] = useState({});
  const [selectedTags, setSelectedTags] = useState([]);
  const [cpuCores, setCpuCores] = useState(1);
  const [memoryGb, setMemoryGb] = useState(2);
  const [deadlineMinutes, setDeadlineMinutes] = useState(60);
  // parallelism P — concurrency ceiling (how many pods the runnable fragments spread across).
  // Rides in resource_requests next to cpu/memory; positive integer, default 1 (one looping pod).
  const [parallelism, setParallelism] = useState(1);
  // Per-run fan-out choice for `x-fragmentable: optional` types (platform metadata, NOT a
  // schema param — docs/plans/parallelization-fanout-mode.md §3/§5). true = fan out per part,
  // false = one whole-dataset run. Initial state comes from the type's x-fragmentable-default.
  const [fragmentable, setFragmentable] = useState(false);
  const [clusterId, setClusterId] = useState(null);
  const [showResourceModal, setShowResourceModal] = useState(false);
  const [showCodeModal, setShowCodeModal] = useState(false);

  const { data: types = {}, isLoading: typesLoading } = useEnvironmentProcessTypes(localEnvironment);
  const createProcessMutation = useCreateProcess();
  const cancelProcessMutation = useCancelProcess();
  // NOTE: do NOT key this query on the current cpu/memory slider values. The returned
  // clusters (and their single-node max_cpu_cores/max_memory_gb, which the sliders bind to)
  // do not depend on the request — get_allowed_clusters ignores resource_requests and the
  // billing select_clusters hook filters purely by contract plan. Keying on the slider value
  // refetched on every drag, briefly emptying `clusters` so the slider max collapsed to its
  // fallback and snapped back — making the sliders jump. Submit-time validation still enforces
  // the real per-cluster limits.
  const { data: clusters = [] } = useAvailableClusters(currentProject);
  const { data: projectTags = [] } = useProjectTags(currentProject);
  const addVersionTagMutation = useAddVersionTag();
  const selectedCluster = clusters.find(c => c.id === clusterId) ?? clusters[0] ?? null;
  const maxCpu = selectedCluster?.max_cpu_cores ?? 8;
  const maxMemory = selectedCluster?.max_memory_gb ?? 32;
  const maxDeadlineMinutes = selectedCluster?.max_runtime_seconds != null
    ? selectedCluster.max_runtime_seconds / 60
    : null;

  // Default to the first allowed cluster once the list loads, if nothing selected yet
  // (or the previously-selected cluster is no longer in the allowed set).
  useEffect(() => {
    if (clusters.length > 0 && !clusters.some(c => c.id === clusterId)) {
      setClusterId(clusters[0].id);
    }
  }, [clusters, clusterId]);

  const handleClusterChange = (id) => {
    setClusterId(id);
    const cluster = clusters.find(c => c.id === id);
    if (!cluster) return;
    setCpuCores(v => Math.min(v, cluster.max_cpu_cores));
    setMemoryGb(v => Math.min(v, cluster.max_memory_gb));
    if (cluster.max_runtime_seconds != null) {
      setDeadlineMinutes(v => Math.min(v, cluster.max_runtime_seconds / 60));
    }
  };

  // Reset all state to defaults when "Process > Create" menu is triggered
  useEffect(() => {
    if (newProcessToken === 0) return;
    setProcessName("");
    if (newProcessDefaults) {
      setLocalEnvironment(newProcessDefaults.environmentId ?? null);
      setLocalType(newProcessDefaults.type ?? null);   // e.g. 'import_skytem'
    } else {
      // No existing config: default to the newest available environment.
      setLocalEnvironment(newestEnvironmentId(environments) || null);
      setLocalType(null);
    }
    setFormData({});
    setSelectedTags([]);
    setCpuCores(1);
    setMemoryGb(2);
    setDeadlineMinutes(60);
    setParallelism(1);
    setFragmentable(false);
    setClusterId(null);
  }, [newProcessToken]); // eslint-disable-line react-hooks/exhaustive-deps

  // No existing config being edited: once environments load, default to the
  // newest one (mirrors the "Process > Create" default). Only runs when there
  // is no active process and nothing has been selected yet.
  useEffect(() => {
    if (activeProcess || localEnvironment) return;
    const newest = newestEnvironmentId(environments);
    if (newest) setLocalEnvironment(newest);
  }, [environments, activeProcess, localEnvironment]);

  // Sync all state from process data when active process/version changes
  useEffect(() => {
    if (!process || !versionObj) return;
    // type/environment are per-version now — seed from the active version, not the process.
    setLocalEnvironment(versionObj.environment?.id);
    setLocalType(versionObj.type);
    setFormData(versionObj.parameters || {});
    setSelectedTags(versionObj.tags || []);
    if (versionObj.resource_requests) {
      const cpuStr = versionObj.resource_requests.cpu ?? "1000m";
      setCpuCores(cpuStr.endsWith('m') ? parseInt(cpuStr) / 1000 : parseFloat(cpuStr));
      setMemoryGb(parseFloat(versionObj.resource_requests.memory ?? "2Gi"));
      setParallelism(parseInt(versionObj.resource_requests.parallelism ?? 1) || 1);
    }
    if (versionObj.deadline_seconds != null) setDeadlineMinutes(versionObj.deadline_seconds / 60);
    // Fan-out choice: the stored value if set, else the type's default (null ⟹ defer to default).
    setFragmentable(versionObj.fragmentable != null ? versionObj.fragmentable : defaultFanOut(versionObj.type));
    setClusterId(versionObj.cluster?.id ?? null);
  }, [activeProcess?.processId, activeProcess?.version]); // eslint-disable-line react-hooks/exhaustive-deps

  // Auto-generate name when type changes in new-process mode
  useEffect(() => {
    if (!activeProcess && localType) {
      const count = processes.filter(p => getLatestProcessType(p) === localType).length;
      setProcessName(`${localType}-${count + 1}`);
    }
  }, [localType, processes, activeProcess]);

  // Reset type (and form data) if not available in newly selected environment
  useEffect(() => {
    if (!typesLoading && localType && Object.keys(types).length > 0 && !types[localType]) {
      setLocalType(null);
      if (!activeProcess) setFormData({});
    }
  }, [localEnvironment, types, typesLoading]); // eslint-disable-line react-hooks/exhaustive-deps

  // First plugin that registers resource_cost_display wins; null if billing is not active.
  const CostDisplay = useMemo(() => hooks.run.resource_cost_display()[0]?.Component ?? null, []);
  // Strip the top-level title/description before handing the schema to the form:
  // the ProcessTypeSelect card already shows them, so RJSF's form header would
  // just duplicate what's right above it. Only the top level is stripped —
  // per-field title/description (nested in `properties`) must stay.
  const rawSchema = localType ? types[localType]?.schema : null;
  // The fan-out checkbox is shown for any fragmentable-aware type (`always`/`optional`/`never`);
  // a capability-absent (whole-only) type has no parts concept, so neither control appears.
  const xFragmentable = rawSchema?.["x-fragmentable"];
  const hasFanOutControl = ["always", "optional", "never"].includes(xFragmentable);
  // `optional` is the only mode the user controls. `always` forces the box checked, `never`
  // forces it unchecked — both greyed out (docs/plans/parallelization-fanout-mode.md §5).
  const fanOutLocked = xFragmentable === "always" || xFragmentable === "never";
  const fanOutChecked = xFragmentable === "always" ? true
    : xFragmentable === "never" ? false
    : !!fragmentable;
  // Parallelism only does anything when the run actually fans out, so it's shown iff the box is
  // checked (always → shown, never → hidden, optional → follows the checkbox).
  const showParallelism = hasFanOutControl && fanOutChecked;
  // The whole-vs-per-part choice is only the user's to persist for `optional` types — `always`
  // and `never` defer to the type default (fragmentable serialized as null).
  const showFanOutChoice = xFragmentable === "optional";
  // Slider ceiling: how many whole pods the cluster's aggregate CPU can hold at this per-pod
  // request. Falls back to the single-node ceiling when the cluster reports no aggregate.
  const aggregateCpu = selectedCluster?.aggregate_max_cpu_cores ?? maxCpu;
  const maxPods = Math.max(1, Math.floor(aggregateCpu / Math.max(cpuCores, 0.1)));
  const effectiveParallelism = Math.min(parallelism, maxPods);
  // Combined help for the single (?) next to the Fan-out checkbox (native-title tooltip,
  // matching the rest of the codebase — no icon/overlay dependency).
  const fanOutHelp =
    "Split the input into its parts and run one job per part, instead of a single run over " +
    "the whole dataset. Each part's result is reused independently on re-run. Leave unchecked " +
    "to process the whole dataset in one run.\n\n" +
    "Parallelism (max pods): the maximum pods to spread this run across. The parts are dealt " +
    "across up to this many pods, each looping its parts in sequence. 1 runs everything in a " +
    "single pod. A ceiling, not a guarantee — the cluster admits as many pods as its quota " +
    "allows. Pod CPU/memory is per-pod, independent of this value.";
  // Keep parallelism within the live slider ceiling (it shrinks when per-pod cpu grows or a
  // smaller cluster is picked). One-way clamp, matching how cpu/mem clamp on cluster change.
  useEffect(() => {
    if (showParallelism && parallelism > maxPods) setParallelism(maxPods);
  }, [maxPods, showParallelism]); // eslint-disable-line react-hooks/exhaustive-deps
  // Initial fan-out choice for a type: its x-fragmentable-default ("parts" ⟹ on), else off.
  const defaultFanOut = (type) => {
    const s = types[type]?.schema;
    return s?.["x-fragmentable"] === "optional" && s["x-fragmentable-default"] === "parts";
  };
  const schema = useMemo(() => {
    if (!rawSchema) return null;
    const { title, description, ...rest } = rawSchema;
    return rest;
  }, [rawSchema]);

  // Dataset dropped onto the editor (D4): candidate process types are those whose
  // main dataset input accepts the dropped dataset. 1 → auto-select; >1 → a menu
  // (the current localType highlighted if it is itself a candidate). The field
  // target inside the editor consumes its own drop first (didDrop guard in the hook).
  const { droppedDict } = useDatasetLookup();
  const [typeMenu, setTypeMenu] = useState(null);

  // value: for a URL field, the dataset's info.json manifest URL — the one canonical
  // committed form (exactly what a manual DatasetSelector pick stores), which represents
  // rooted and rootless datasets alike and which the backend resolves to a .msgpack at
  // launch (docs/plans/parallelization/10-dataset-param-canonical-form.md). Falls back to
  // the root `url` only if a dataset somehow exposes no info_url. For a datasetPath field,
  // the pinned <proc>.<ver>.<ds> path.
  const applyCandidate = ({ type, field }, item, dict) => {
    const value = field.format === 'dataset' ? (dict.info_url || dict.url) : item.datasetPath;
    if (type === localType) setFormData(fd => ({ ...fd, [field.name]: value }));
    else { setLocalType(type); setFragmentable(defaultFanOut(type)); setFormData({ [field.name]: value }); }
  };

  const onEditorDrop = (item, offset) => {
    const dict = droppedDict(item);
    if (!dict) return;
    const cands = compatibleProcessTypes(types, dict);
    if (cands.length === 0) return;
    if (cands.length === 1) { applyCandidate(cands[0], item, dict); return; }
    setTypeMenu({ x: offset?.x ?? 0, y: offset?.y ?? 0, cands, item, dict });
  };

  const editorDropRef = useDatasetDrop(
    onEditorDrop,
    item => { const d = droppedDict(item); return !!d && compatibleProcessTypes(types, d).length > 0; },
  );

  if (activeProcess && (!process || !versionObj)) return null;

  const handleCreateNew = () => {
    if (localType) {
      const count = processes.filter(p => getLatestProcessType(p) === localType).length;
      setProcessName(`${localType}-${count + 1}`);
    }
    setActiveProcess(null);
    // environment, type, formData, tags, resources all carry over naturally
  };

  // Build the process-default version payload from the current editor state (same fields as
  // handleSubmit minus name/inputs/outputs; tags resolved to their names — Decision 8).
  const buildVersionBody = () => ({
    type: localType,
    environment_id: localEnvironment,
    parameters: cleanFormData(formData) || {},
    resource_requests: {
      cpu: `${Math.floor(cpuCores * 1000)}m`,
      memory: `${memoryGb}Gi`,
      "ephemeral-storage": "10Gi",
      parallelism,
    },
    deadline_seconds: deadlineMinutes * 60,
    // Fan-out mode is a sibling of resource_requests, not a parameter; only meaningful for
    // `optional` types (null otherwise — docs/plans/parallelization-fanout-mode.md §3/§5).
    fragmentable: showFanOutChoice ? fragmentable : null,
    cluster_id: clusterId || null,
    tag_names: selectedTags.map(t => t.name),
  });

  // Apply a default's version to the editor (client-side, lenient on resources — Decision 7).
  const handleApplyDefault = (def, v) => {
    setLocalEnvironment(v.environment_id);   // hard pin
    setLocalType(v.type);
    setFormData(v.parameters || {});
    // Fan-out mode: the stored value if set, else the type's default.
    setFragmentable(v.fragmentable != null ? v.fragmentable : defaultFanOut(v.type));

    // Tags by name: match each stored name against the current project's tags; skip unmatched.
    const matched = (v.tag_names || [])
      .map(name => projectTags.find(t => t.name === name))
      .filter(Boolean);
    setSelectedTags(matched);

    // Resources (parsed the same way the "edit existing version" effect does).
    let nextCpu = 1, nextMem = 2, nextDeadline = 60;
    if (v.resource_requests) {
      const cpuStr = v.resource_requests.cpu ?? "1000m";
      nextCpu = cpuStr.endsWith('m') ? parseInt(cpuStr) / 1000 : parseFloat(cpuStr);
      nextMem = parseFloat(v.resource_requests.memory ?? "2Gi");
      setParallelism(parseInt(v.resource_requests.parallelism ?? 1) || 1);
    }
    if (v.deadline_seconds != null) nextDeadline = v.deadline_seconds / 60;

    // Cluster: use the pinned one only if it's in the user's allowed set, else keep the editor
    // default (current selection / first allowed). Clamp cpu/mem/deadline to that cluster's
    // maxima so we never request more than the user may (Decision 7).
    const pinned = clusters.find(c => c.id === v.k8s_cluster_id);
    const target = pinned ?? clusters.find(c => c.id === clusterId) ?? clusters[0] ?? null;
    if (pinned) setClusterId(pinned.id);
    if (target) {
      nextCpu = Math.min(nextCpu, target.max_cpu_cores);
      nextMem = Math.min(nextMem, target.max_memory_gb);
      if (target.max_runtime_seconds != null) {
        nextDeadline = Math.min(nextDeadline, target.max_runtime_seconds / 60);
      }
    }
    setCpuCores(nextCpu);
    setMemoryGb(nextMem);
    setDeadlineMinutes(nextDeadline);
  };

  // The version body as the "edit as code" modal shows it. Matches the ProcessInfo widget's
  // shape (merged process + version object: `environment`/`cluster`/`tags` as objects, not
  // `environment_id`/`cluster_id`/`tag_names`) so a version dumped by ProcessInfo can be
  // pasted straight into the modal. Full objects (with names) are looked up from context for
  // readability; falls back to id-only if the referenced row isn't loaded.
  const buildCodeBody = () => {
    const env = environments?.find(e => e.id === localEnvironment);
    const cluster = clusters.find(c => c.id === clusterId);
    return {
      type: localType,
      environment: env ? { id: env.id, name: env.name } : (localEnvironment ? { id: localEnvironment } : null),
      parameters: cleanFormData(formData) || {},
      resource_requests: {
        cpu: `${Math.floor(cpuCores * 1000)}m`,
        memory: `${memoryGb}Gi`,
        "ephemeral-storage": "10Gi",
        parallelism,
      },
      deadline_seconds: deadlineMinutes * 60,
      fragmentable: showFanOutChoice ? fragmentable : null,
      cluster: cluster ? { id: cluster.id, name: cluster.name } : null,
      tags: selectedTags.map(t => ({ name: t.name })),
    };
  };

  // Apply an edited version body (from the "Edit as code" modal) back into editor state.
  // Accepts the ProcessInfo shape (`environment`/`cluster`/`tags` objects) as well as the
  // process-default shape (`environment_id`/`cluster_id`/`tag_names`). Environment, cluster and
  // tags are looked up against the loaded lists by id if an id is present, else by name; all
  // other fields on those objects (a cluster's read-only maxima, etc.) are ignored. Resources
  // are parsed the same way as the version-sync effect. No clamping to cluster maxima —
  // submit-time validation enforces the real per-cluster limits.
  const handleApplyCode = (body) => {
    setLocalType(body.type);

    const envRef = body.environment ?? (body.environment_id != null ? { id: body.environment_id } : null);
    const env = resolveRow(environments, envRef);
    setLocalEnvironment(env?.id ?? envRef?.id ?? null);

    setFormData(body.parameters || {});
    // Fan-out mode: the body's value if set, else the (edited) type's default.
    setFragmentable(body.fragmentable != null ? body.fragmentable : defaultFanOut(body.type));
    if (body.resource_requests) {
      const cpuStr = body.resource_requests.cpu ?? "1000m";
      setCpuCores(cpuStr.endsWith('m') ? parseInt(cpuStr) / 1000 : parseFloat(cpuStr));
      setMemoryGb(parseFloat(body.resource_requests.memory ?? "2Gi"));
      setParallelism(parseInt(body.resource_requests.parallelism ?? 1) || 1);
    }
    if (body.deadline_seconds != null) setDeadlineMinutes(body.deadline_seconds / 60);

    const clusterRef = body.cluster ?? (body.cluster_id != null ? { id: body.cluster_id } : null);
    const cluster = resolveRow(clusters, clusterRef);
    setClusterId(cluster?.id ?? clusterRef?.id ?? null);

    const tagRefs = body.tags ?? (body.tag_names ? body.tag_names.map(name => ({ name })) : []);
    setSelectedTags(tagRefs.map(ref => resolveRow(projectTags, ref)).filter(Boolean));
  };

  const handleSubmit = ({ formData: submittedData }) => {
    const cleanedData = cleanFormData(submittedData);
    const resourceRequests = {
      cpu: `${Math.floor(cpuCores * 1000)}m`,
      memory: `${memoryGb}Gi`,
      "ephemeral-storage": "10Gi",
      parallelism
    };
    if (isExisting) {
      createProcessMutation.mutate({
        proc: {
          id: process.id, name: process.name, type: localType,
          environment: { id: localEnvironment }, params: cleanedData,
          resource_requests: resourceRequests, deadline_seconds: deadlineMinutes * 60,
          fragmentable: showFanOutChoice ? fragmentable : null,
          cluster: clusterId ? { id: clusterId } : null,
        },
        projectId: currentProject
      }, {
        onSuccess: async (updatedProcess) => {
          await invalidateProject();
          setActiveProcess({ processId: process.id, version: getLatestVersion(updatedProcess) });
          activateProcessLog();
        },
        onError: (error) => { console.error(error); alert("Failed to create new version"); }
      });
    } else {
      createProcessMutation.mutate({
        proc: {
          name: processName, type: localType, environment: { id: localEnvironment },
          params: cleanedData, resource_requests: resourceRequests,
          deadline_seconds: deadlineMinutes * 60, cluster: clusterId ? { id: clusterId } : null,
          fragmentable: showFanOutChoice ? fragmentable : null,
          inputs: [], outputs: []
        },
        projectId: currentProject
      }, {
        onSuccess: async (newProcess) => {
          await Promise.all(selectedTags.map(tag =>
            addVersionTagMutation.mutateAsync({ processId: newProcess.id, version: 1, tagId: tag.id, projectId: currentProject })
          ));
          await invalidateProject();
          setActiveProcess({ processId: newProcess.id, version: 1 });
          activateProcessLog();
        },
        onError: (error) => { console.error(error); alert("Failed to create process"); }
      });
    }
  };

  return (
    <div className="container-fluid" ref={editorDropRef}>
      <div className="row">
        <div className="col-md-6">
          <div className="d-flex flex-wrap align-items-center gap-2 mb-3">
            <h3 className="mb-0">
              {isExisting ? `${process.name} – Parameters (v${activeProcess.version})` : "New process – Parameters"}
            </h3>
            {isExisting && (
              <Button variant="outline-primary" size="sm" onClick={handleCreateNew}>
                Create new
              </Button>
            )}
            {localType && (
              <Button variant="outline-secondary" size="sm" onClick={() => setShowCodeModal(true)}>
                <i className="fa fa-code me-2" />Edit as code…
              </Button>
            )}
            {isExisting && (versionObj.state === 'queued' || versionObj.state === 'starting' || versionObj.state === 'running') && (
              <Button
                variant="outline-danger" size="sm"
                disabled={cancelProcessMutation.isPending}
                onClick={() => cancelProcessMutation.mutate(
                  { processId: process.id, version: activeProcess.version, projectId: currentProject },
                  { onSuccess: () => invalidateProject(), onError: () => alert("Failed to cancel process") }
                )}
              >
                Cancel
              </Button>
            )}
          </div>

          {!isExisting && (
            <div className="mb-3">
              <label className="form-label">Process Name: </label>
              <input
                type="text" className="form-control" value={processName} required
                placeholder="Enter process name" onChange={e => setProcessName(e.target.value)}
              />
            </div>
          )}

          {currentProject && (
            <div className="mb-3">
              <label className="form-label">Default: </label>
              <ProcessDefaultSelect
                types={types}
                currentProject={currentProject}
                isAdmin={!!user?.is_admin}
                buildVersionBody={buildVersionBody}
                activeSchema={rawSchema}
                formData={formData}
                onApply={handleApplyDefault}
              />
            </div>
          )}

          {localEnvironment && (
            <div className="mb-3">
              <label className="form-label">Process Type: </label>
              <ProcessTypeSelect
                types={types}
                value={localType}
                disabled={typesLoading}
                loading={typesLoading}
                onChange={t => { setLocalType(t); setFragmentable(defaultFanOut(t)); if (!isExisting) setFormData({}); }}
              />
            </div>
          )}
        </div>

        <div className="col-md-6">
          <h3 className="d-flex justify-content-between align-items-center">
            Resource Configuration
            <Button variant="link" size="sm" onClick={() => setShowResourceModal(true)} className="p-0" title="Edit resources">
              <i className="fa fa-edit"></i>
            </Button>
          </h3>
          <Card>
            <Card.Body>
              <div className="mb-2"><strong>Cluster:</strong> {(isExisting && !showResourceModal ? versionObj.cluster?.name : selectedCluster?.name) ?? "—"}</div>
              <div className="mb-2"><strong>CPU:</strong> {cpuCores} cores</div>
              <div className="mb-2"><strong>Memory:</strong> {memoryGb} GB</div>
              <div className="mb-2"><strong>Deadline:</strong> {deadlineMinutes} minutes</div>
              {hasFanOutControl && <div className="mb-2"><strong>Fan-out:</strong> {fanOutChecked ? "one run per part" : "one whole-dataset run"}</div>}
              {showParallelism && <div className="mb-2"><strong>Parallelism:</strong> {effectiveParallelism} {effectiveParallelism === 1 ? "pod" : "pods"}</div>}
            </Card.Body>
            {CostDisplay && (
              <Card.Footer className="text-muted">
                <CostDisplay
                  cpuCores={cpuCores} memoryGb={memoryGb} deadlineMinutes={deadlineMinutes}
                  accountData={user} variant="summary"
                />
              </Card.Footer>
            )}
          </Card>
          <div className="mt-3 d-flex align-items-center">
            <label className="form-label mb-0 me-2">Software version: </label>
            <EnvironmentSelect
              environments={environments}
              value={localEnvironment}
              disabled={environmentsLoading}
              loading={environmentsLoading}
              onChange={id => setLocalEnvironment(id)}
            />
          </div>
          <div className="mt-3">
            <label className="form-label">Tags: </label>
            {isExisting ? (
              <TagSelector
                processId={process.id} version={activeProcess.version}
                currentTags={versionObj.tags || []} projectId={currentProject} variant="inline"
              />
            ) : (
              <TagSelector
                currentTags={selectedTags} onChange={setSelectedTags}
                projectId={currentProject} variant="inline"
              />
            )}
          </div>
        </div>
      </div>

      <Modal show={showResourceModal} onHide={() => setShowResourceModal(false)}>
        <Modal.Header closeButton>
          <Modal.Title>Edit Resource Configuration</Modal.Title>
        </Modal.Header>
        <Modal.Body>
          <div className="mb-3">
            <label className="form-label">Cluster: </label>
            <select
              className="form-select" value={clusterId || ""}
              onChange={e => handleClusterChange(e.target.value)}
            >
              {clusters.length === 0 && <option value="">No clusters available</option>}
              {clusters.map(c => <option key={c.id} value={c.id}>{c.name}</option>)}
            </select>
          </div>
          <div className="mb-3">
            <label className="form-label">CPU (cores): {cpuCores}</label>
            <input type="range" className="form-range" min="0.1" max={maxCpu} step="0.1"
              value={cpuCores} onChange={e => setCpuCores(parseFloat(e.target.value))} />
          </div>
          <div className="mb-3">
            <label className="form-label">Memory (GB): {memoryGb}</label>
            <input type="range" className="form-range" min="0.5" max={maxMemory} step="0.5"
              value={memoryGb} onChange={e => setMemoryGb(parseFloat(e.target.value))} />
          </div>
          {/* A single task runs in one pod, which must fit on one node, so its ceiling is the
              cluster's single-node capacity (maxCpu/maxMemory). Only surface the aggregate when it
              actually differs — on a single-node cluster the two numbers are equal and the split
              would just be confusing. */}
          {selectedCluster
            && selectedCluster.aggregate_max_cpu_cores != null
            && (selectedCluster.aggregate_max_cpu_cores !== maxCpu
              || selectedCluster.aggregate_max_memory_gb !== maxMemory) && (
            <div className="mb-3 text-muted small">
              A single task can request at most <strong>{maxCpu}</strong> cores / <strong>{maxMemory}</strong> GB
              (one node's capacity). This cluster can queue up to <strong>{selectedCluster.aggregate_max_cpu_cores}</strong> cores
              / <strong>{selectedCluster.aggregate_max_memory_gb}</strong> GB in total across autoscaled nodes.
            </div>
          )}
          <div className="mb-3">
            <label className="form-label">Deadline (minutes)</label>
            <input type="number" className="form-control" min="1" {...(maxDeadlineMinutes != null ? { max: maxDeadlineMinutes } : {})}
              value={deadlineMinutes} onChange={e => setDeadlineMinutes(parseInt(e.target.value) || 60)} />
          </div>
          {hasFanOutControl && (
          <div className="mb-3">
            <div className="form-check">
              <input className="form-check-input" type="checkbox" id="fanout-checkbox"
                checked={fanOutChecked} disabled={fanOutLocked}
                onChange={e => setFragmentable(e.target.checked)} />
              <label className="form-check-label" htmlFor="fanout-checkbox">Fan-out (one run per part)</label>
              <span className="ms-2 text-secondary" title={fanOutHelp}
                style={{ cursor: 'help', display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
                  width: '1.15em', height: '1.15em', borderRadius: '50%', border: '1px solid currentColor',
                  fontSize: '0.75em', lineHeight: 1 }}>?</span>
            </div>
            {showParallelism && (
            <div className="mt-2 ms-4">
              <label className="form-label mb-1">
                Parallelism: {effectiveParallelism} {effectiveParallelism === 1 ? "pod" : "pods"}
              </label>
              <input type="range" className="form-range" min="1" max={maxPods} step="1"
                value={effectiveParallelism} onChange={e => setParallelism(parseInt(e.target.value) || 1)} />
            </div>
            )}
          </div>
          )}
          {CostDisplay && (
            <div className="alert alert-info">
              <CostDisplay
                cpuCores={cpuCores} memoryGb={memoryGb} deadlineMinutes={deadlineMinutes}
                accountData={user} variant="detailed"
              />
            </div>
          )}
        </Modal.Body>
        <Modal.Footer>
          <Button variant="secondary" onClick={() => setShowResourceModal(false)}>Close</Button>
        </Modal.Footer>
      </Modal>

      {schema && (
        <CustomForm
          schema={schema}
          formData={formData}
          validator={validator}
          onChange={e => setFormData(cleanFormData(e.formData))}
          onSubmit={handleSubmit}
        />
      )}

      {localType && (
        <ProcessCodeModal
          show={showCodeModal}
          onHide={() => setShowCodeModal(false)}
          body={buildCodeBody()}
          onApply={handleApplyCode}
        />
      )}

      {typeMenu && (
        <DatasetDropMenu
          x={typeMenu.x}
          y={typeMenu.y}
          showPin={false}
          highlightName={localType}
          items={typeMenu.cands.map(c => ({ name: c.type, label: typeTitle(c.type, types[c.type]) }))}
          onPick={picked => {
            applyCandidate(typeMenu.cands.find(c => c.type === picked.name), typeMenu.item, typeMenu.dict);
            setTypeMenu(null);
          }}
          onClose={() => setTypeMenu(null)}
        />
      )}
    </div>
  );
}

ProcessEditor.title = "Process editor";
