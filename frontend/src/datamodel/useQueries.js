import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { useContext } from 'react';
import { AuthContext } from '../AuthContext';
import {
  getProcesses,
  createProcess,
  getDataset,
  searchDatasets,
  getProcessOutputDatasets,
  getEnvironments,
  getPublicEnvironments,
  createEnvironment,
  getEnvironmentProcessTypes,
  getProjects,
  createProject,
  exportProject,
  getProjectExport,
  importProject,
  getProjectImport,
  getAvailableClusters,
  getAvailableStorageBackends,
  getClusterQueues,
  getProjectMembers,
  getProjectInvites,
  createProjectInvite,
  cancelProjectInvite,
  cancelProcessVersion,
  leaveProject,
  getInviteInfo,
  acceptInvite,
  getPublications,
  createPublication,
  deletePublication,
  getPublicPublications,
  updatePublication,
  getProjectTags,
  createProjectTag,
  updateProjectTag,
  deleteProjectTag,
  addVersionTag,
  removeVersionTag,
  getPlugins,
  enablePlugin,
  disablePlugin,
  upgradePlugin,
  getWorkspaces,
  getPublicWorkspaces,
  getWorkspace,
  saveWorkspace,
  saveWorkspaceVersion,
  updateWorkspace,
  forkWorkspace,
  deleteWorkspace,
  getProcessDefaults,
  getPublicProcessDefaults,
  getProcessDefault,
  saveProcessDefault,
  saveProcessDefaultVersion,
  listSystems,
  createSystem,
} from './api';

// Query keys
export const queryKeys = {
  projects: ['projects'],
  environments: (projectId) => ['environments', projectId],
  publicEnvironments: ['publicEnvironments'],
  environmentProcessTypes: (envId) => ['environmentProcessTypes', envId],
  processes: (projectId) => ['processes', projectId],
  dataset: (id) => ['dataset', id],
  datasets: (search, completedOnly, projectId) => ['datasets', { search, completedOnly, projectId }],
  processOutputDatasets: (processId, version) => ['processOutputDatasets', processId, version],
  availableClusters: (projectId, resourceRequests) => ['availableClusters', projectId, resourceRequests?.cpu, resourceRequests?.memory],
  availableStorageBackends: ['availableStorageBackends'],
  clusterQueues: ['clusterQueues'],
  projectExport: (projectId, exportId) => ['projectExport', projectId, exportId],
  projectImport: (importId) => ['projectImport', importId],
  projectMembers: (projectId) => ['projectMembers', projectId],
  projectInvites: (projectId) => ['projectInvites', projectId],
  publications: (projectId) => ['publications', projectId],
  publicPublications: ['publicPublications'],
  inviteInfo: (token) => ['inviteInfo', token],
  projectTags: (projectId) => ['projectTags', projectId],
  workspaces: (projectId) => ['workspaces', projectId],
  publicWorkspaces: ['publicWorkspaces'],
  workspace: (id, projectId) => ['workspace', id, projectId ?? null],
  processDefaults: (projectId) => ['processDefaults', projectId],
  publicProcessDefaults: ['publicProcessDefaults'],
  processDefault: (id, projectId) => ['processDefault', id, projectId ?? null],
  systems: (projectId) => ['systems', projectId],
};

// Hook to fetch all projects. viewingId (a project or publication id currently being
// viewed) is pinned to the front of the list when it isn't already present — this lets
// an anonymous viewer with a publication link see that one entry even when not logged in.
export function useProjects(viewingId = null) {
  const { isAuthenticated } = useContext(AuthContext);
  return useQuery({
    queryKey: [...queryKeys.projects, viewingId],
    queryFn: () => getProjects(viewingId),
    enabled: isAuthenticated || !!viewingId,
    staleTime: 5 * 60 * 1000, // 5 minutes
  });
}

// Hook to create a project
export function useCreateProject() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ name, storageBackendId }) => createProject(name, storageBackendId),
    onSuccess: () => {
      // Invalidate and refetch projects list
      queryClient.invalidateQueries({ queryKey: queryKeys.projects });
    },
  });
}

// Hook to start a project export job (fire-and-forget; poll its progress with useProjectExport)
export function useExportProject() {
  return useMutation({
    mutationFn: (projectId) => exportProject(projectId),
  });
}

// Polls an export job until it reaches a terminal state (done/failed).
export function useProjectExport(projectId, exportId, options = {}) {
  return useQuery({
    queryKey: queryKeys.projectExport(projectId, exportId),
    queryFn: () => getProjectExport(projectId, exportId),
    enabled: !!projectId && !!exportId,
    refetchInterval: (query) => {
      const state = query.state.data?.state;
      return state === 'done' || state === 'failed' ? false : 2000;
    },
    ...options,
  });
}

// Hook to seed an already-created (empty) project from a previously-uploaded export zip.
// The zip must have been uploaded into that same project.
export function useImportProject() {
  return useMutation({
    mutationFn: ({ projectId, uploadId }) => importProject(projectId, uploadId),
  });
}

// Polls an import job until it reaches a terminal state (done/failed).
export function useProjectImport(importId, options = {}) {
  return useQuery({
    queryKey: queryKeys.projectImport(importId),
    queryFn: () => getProjectImport(importId),
    enabled: !!importId,
    refetchInterval: (query) => {
      const state = query.state.data?.state;
      return state === 'done' || state === 'failed' ? false : 2000;
    },
    ...options,
  });
}

// Storage backends are not live/quota-based (unlike cluster limits), so a normal staleTime applies.
export function useAvailableStorageBackends() {
  return useQuery({
    queryKey: queryKeys.availableStorageBackends,
    queryFn: getAvailableStorageBackends,
    staleTime: 5 * 60 * 1000, // 5 minutes
  });
}

// Hook to fetch the live per-cluster Kueue queue view. Manual reload only (Decision 6):
// no refetchInterval / WebSocket, staleTime Infinity — the widget calls refetch() on demand.
export function useClusterQueues() {
  const { isAuthenticated } = useContext(AuthContext);
  return useQuery({
    queryKey: queryKeys.clusterQueues,
    queryFn: getClusterQueues,
    enabled: isAuthenticated,
    staleTime: Infinity,
  });
}

// Hook to fetch a project's environments (super-public base runners + project-local).
// Lightweight rows (no process_types) — fetch a selected env's schemas with
// useEnvironmentProcessTypes.
export function useEnvironments(projectId) {
  return useQuery({
    queryKey: queryKeys.environments(projectId),
    queryFn: () => getEnvironments(projectId),
    enabled: !!projectId,
    staleTime: 5 * 60 * 1000, // 5 minutes
  });
}

// Hook to fetch the public environment gallery (all is_public environments, any project) —
// backs the environment search box.
export function usePublicEnvironments() {
  return useQuery({
    queryKey: queryKeys.publicEnvironments,
    queryFn: getPublicEnvironments,
    staleTime: 5 * 60 * 1000, // 5 minutes
  });
}

// Hook to fetch process types for a specific environment
export function useEnvironmentProcessTypes(environmentId, options = {}) {
  return useQuery({
    queryKey: queryKeys.environmentProcessTypes(environmentId),
    queryFn: () => getEnvironmentProcessTypes(environmentId),
    enabled: !!environmentId,
    staleTime: 5 * 60 * 1000, // 5 minutes
    ...options,
  });
}

// The same cache entry as useEnvironmentProcessTypes, for code that cannot call a hook
// (an event handler or an async callback).
export function fetchEnvironmentProcessTypes(queryClient, environmentId) {
  return queryClient.fetchQuery({
    queryKey: queryKeys.environmentProcessTypes(environmentId),
    queryFn: () => getEnvironmentProcessTypes(environmentId),
    staleTime: 5 * 60 * 1000, // 5 minutes
  });
}

// Versions in one of these states can still change; everything else is terminal/immutable.
const ACTIVE_STATES = new Set(['queued', 'starting', 'running']);

// Projects flagged for a full (non-incremental) reload on their next refetch — set on
// websocket reconnect, where the client may have missed state signals while disconnected.
const fullReloadProjects = new Set();
export function markProcessesFullReload(projectId) {
  if (projectId) fullReloadProjects.add(projectId);
}

// The incremental-refetch watermark: the oldest created_at among versions that can still
// change. Every version created before it is terminal, so a `created_after = watermark`
// slice is guaranteed to include everything live. With no active versions the watermark is
// the newest created_at seen (so the slice returns ≈ nothing). Returns null when there is
// nothing cached to anchor against → caller does a full load.
// See docs/plans/incremental-process-list-refetch.md.
function processesWatermark(processes) {
  if (!Array.isArray(processes) || processes.length === 0) return null;
  let oldestActive = null;
  let newestSeen = null;
  for (const p of processes) {
    for (const v of p.versions || []) {
      if (!v.created_at) continue;
      if (newestSeen === null || v.created_at > newestSeen) newestSeen = v.created_at;
      if (ACTIVE_STATES.has(v.state) && (oldestActive === null || v.created_at < oldestActive)) {
        oldestActive = v.created_at;
      }
    }
  }
  return oldestActive ?? newestSeen;
}

// Merge a post-watermark slice onto the previously cached full list: update/insert versions
// by (process_id, version), insert brand-new processes, and refresh process-level fields.
// Processes untouched by the slice (entirely below the watermark) are carried through as-is.
function mergeProcessSlice(prev, slice) {
  const byId = new Map(prev.map(p => [p.id, p]));
  for (const sp of slice) {
    const existing = byId.get(sp.id);
    if (!existing) {
      byId.set(sp.id, sp);
      continue;
    }
    const versions = new Map((existing.versions || []).map(v => [v.version, v]));
    for (const sv of sp.versions || []) versions.set(sv.version, sv);
    byId.set(sp.id, {
      ...existing,
      ...sp, // refresh name / flow_x / flow_y / project_id from the slice
      versions: Array.from(versions.values()).sort((a, b) => a.version - b.version),
    });
  }
  return Array.from(byId.values());
}

// Hook to fetch all processes.
//
// Initial load is the full `?verbose=true` history. Every subsequent refetch (driven by the
// /ws state signal) pulls only the post-watermark slice and merges it onto the cached list,
// so a state change no longer re-pulls the whole project history. A flagged full reload (set
// on websocket reconnect) falls back to a full load. See
// docs/plans/incremental-process-list-refetch.md.
export function useProcesses(projectId = null) {
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: queryKeys.processes(projectId),
    queryFn: async () => {
      const prev = queryClient.getQueryData(queryKeys.processes(projectId));
      const forceFull = fullReloadProjects.delete(projectId);
      const watermark = forceFull ? null : processesWatermark(prev);
      if (!watermark) return getProcesses(projectId);
      const slice = await getProcesses(projectId, watermark);
      return mergeProcessSlice(prev, slice);
    },
    enabled: !!projectId,
    staleTime: 10 * 1000, // 10 seconds
  });
}

// Hook to fetch a single dataset
export function useDataset(datasetId, projectId, options = {}) {
  return useQuery({
    queryKey: queryKeys.dataset(datasetId),
    queryFn: () => getDataset(datasetId, projectId),
    enabled: !!datasetId && !!projectId,
    staleTime: 30 * 1000, // 30 seconds
    ...options,
  });
}

// Hook to search datasets
export function useSearchDatasets(search = "", completedOnly = true, projectId = null, options = {}) {
  return useQuery({
    queryKey: queryKeys.datasets(search, completedOnly, projectId),
    queryFn: () => searchDatasets(search, completedOnly, projectId),
    enabled: !!projectId,
    staleTime: 10 * 1000, // 10 seconds
    ...options,
  });
}

// Hook to fetch process output datasets
export function useProcessOutputDatasets(process, version, projectId, options = {}) {
  // Include process state in query key so it refetches when state changes
  const versionObj = process?.versions?.find(v => v.version === version);
  const state = versionObj?.state || 'unknown';

  return useQuery({
    queryKey: [...queryKeys.processOutputDatasets(process?.id, version), state],
    queryFn: () => getProcessOutputDatasets(process, version, projectId),
    enabled: !!process && version != null && !!projectId,
    staleTime: 30 * 1000, // 30 seconds
    ...options,
  });
}

// Hook to create an environment
export function useCreateEnvironment(projectId) {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: createEnvironment,
    onSuccess: () => {
      // Invalidate the project-scoped list and the public gallery.
      queryClient.invalidateQueries({ queryKey: queryKeys.environments(projectId) });
      queryClient.invalidateQueries({ queryKey: queryKeys.publicEnvironments });
    },
  });
}

// Hook to create a process
// NOTE: Does NOT auto-invalidate queries. Callers must use ProcessContext invalidation helpers.
export function useCreateProcess() {
  return useMutation({
    mutationFn: ({ proc, projectId }) => createProcess(proc, projectId),
  });
}

// Hook to cancel a process version
// NOTE: Does NOT auto-invalidate queries. Callers must use ProcessContext invalidation helpers.
export function useCancelProcess() {
  return useMutation({
    mutationFn: ({ processId, version, projectId }) => cancelProcessVersion(processId, version, projectId),
  });
}

// Live limits are cluster-specific and can change (Kueue quota), so no staleTime — refetch on
// every cluster/resource-request change that alters the query key.
export function useAvailableClusters(projectId, resourceRequests) {
  return useQuery({
    queryKey: queryKeys.availableClusters(projectId, resourceRequests),
    queryFn: () => getAvailableClusters(projectId, resourceRequests),
  });
}

export function useProjectMembers(projectId) {
  return useQuery({
    queryKey: queryKeys.projectMembers(projectId),
    queryFn: () => getProjectMembers(projectId),
    enabled: !!projectId,
    staleTime: 30 * 1000,
  });
}

export function useProjectInvites(projectId) {
  return useQuery({
    queryKey: queryKeys.projectInvites(projectId),
    queryFn: () => getProjectInvites(projectId),
    enabled: !!projectId,
    staleTime: 30 * 1000,
  });
}

export function useInviteMember(projectId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (email) => createProjectInvite(projectId, email),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.projectInvites(projectId) });
    },
  });
}

export function useCancelInvite(projectId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (inviteId) => cancelProjectInvite(projectId, inviteId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.projectInvites(projectId) });
    },
  });
}

export function useLeaveProject(projectId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => leaveProject(projectId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.projects });
    },
  });
}

export function usePublications(projectId) {
  return useQuery({
    queryKey: queryKeys.publications(projectId),
    queryFn: () => getPublications(projectId),
    enabled: !!projectId,
    staleTime: 30 * 1000,
  });
}

export function useCreatePublication(projectId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ findable, allowAnonymous }) => createPublication(projectId, { findable, allowAnonymous }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.publications(projectId) });
    },
  });
}

export function useDeletePublication(projectId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (publicationId) => deletePublication(projectId, publicationId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.publications(projectId) });
    },
  });
}

export function usePublicPublications() {
  return useQuery({
    queryKey: queryKeys.publicPublications,
    queryFn: getPublicPublications,
    staleTime: 30 * 1000,
  });
}

export function useUpdatePublication(projectId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ publicationId, findable, superpublic }) => updatePublication(projectId, publicationId, { findable, superpublic }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.publications(projectId) });
      queryClient.invalidateQueries({ queryKey: queryKeys.projects });
      queryClient.invalidateQueries({ queryKey: queryKeys.publicPublications });
    },
  });
}

export function useInviteInfo(token) {
  return useQuery({
    queryKey: queryKeys.inviteInfo(token),
    queryFn: () => getInviteInfo(token),
    enabled: !!token,
    staleTime: 60 * 1000,
    retry: false,
  });
}

export function useAcceptInvite() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (token) => acceptInvite(token),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.projects });
    },
  });
}

export function useProjectTags(projectId) {
  return useQuery({
    queryKey: queryKeys.projectTags(projectId),
    queryFn: () => getProjectTags(projectId),
    enabled: !!projectId,
    staleTime: 30 * 1000,
  });
}

export function useCreateTag(projectId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (tag) => createProjectTag(projectId, tag),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.projectTags(projectId) });
    },
  });
}

export function useUpdateTag(projectId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ tagId, tag }) => updateProjectTag(projectId, tagId, tag),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.projectTags(projectId) });
    },
  });
}

export function useDeleteTag(projectId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (tagId) => deleteProjectTag(projectId, tagId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.projectTags(projectId) });
    },
  });
}

// NOTE: Does NOT auto-invalidate. Callers must use ProcessContext invalidation helpers.
export function useAddVersionTag() {
  return useMutation({
    mutationFn: ({ processId, version, tagId, projectId }) => addVersionTag(processId, version, tagId, projectId),
  });
}

// NOTE: Does NOT auto-invalidate. Callers must use ProcessContext invalidation helpers.
export function useRemoveVersionTag() {
  return useMutation({
    mutationFn: ({ processId, version, tagId, projectId }) => removeVersionTag(processId, version, tagId, projectId),
  });
}

// ── Plugin queries ────────────────────────────────────────────────────────────

export function usePlugins() {
  const { isAuthenticated } = useContext(AuthContext);
  return useQuery({
    queryKey: ['plugins'],
    queryFn: getPlugins,
    enabled: isAuthenticated,
    staleTime: 5 * 60 * 1000,
  });
}

export function useEnablePlugin() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id) => enablePlugin(id),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['plugins'] }),
  });
}

export function useDisablePlugin() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id) => disablePlugin(id),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['plugins'] }),
  });
}

export function useUpgradePlugin() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id) => upgradePlugin(id),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['plugins'] }),
  });
}

// NOTE: there is no useInstallPlugin(). A frontend plugin is built by creating a
// `build_frontend_plugin` process in the Process Editor (its schema drives the form); it
// auto-registers when the build completes and then appears in usePlugins(). This widget only
// enables/disables already-registered plugins.

// ── Workspace queries ─────────────────────────────────────────────────────────

// Each workspace embeds its full version list (including layout), so selecting a
// workspace/version in the UI never needs a follow-up fetch.
export function useWorkspaces(projectId) {
  return useQuery({
    queryKey: queryKeys.workspaces(projectId),
    queryFn: () => getWorkspaces(projectId),
    enabled: !!projectId,
    staleTime: 30 * 1000,
  });
}

export function usePublicWorkspaces() {
  return useQuery({
    queryKey: queryKeys.publicWorkspaces,
    queryFn: getPublicWorkspaces,
    staleTime: 30 * 1000,
  });
}

// projectId is the current viewing context (a real project id or a publication id). It's
// threaded to the backend so a publication viewer can read the project's non-public workspaces,
// and included in the query key so a global fetch and a publication-scoped fetch of the same
// workspace don't collide in cache. Pass nothing for a plain global-public fetch (e.g. 'default').
export function useWorkspace(workspaceId, projectId = null, options = {}) {
  return useQuery({
    queryKey: queryKeys.workspace(workspaceId, projectId),
    queryFn: () => getWorkspace(workspaceId, projectId),
    enabled: !!workspaceId,
    staleTime: 30 * 1000,
    ...options,
  });
}

// The same three queries for use outside a component (setCurrentProject), sharing the hooks'
// cache: a list the hooks already hold is returned without a request.
export function fetchWorkspaces(queryClient, projectId) {
  return queryClient.fetchQuery({
    queryKey: queryKeys.workspaces(projectId),
    queryFn: () => getWorkspaces(projectId),
    staleTime: 30 * 1000,
  });
}

export function fetchPublicWorkspaces(queryClient) {
  return queryClient.fetchQuery({
    queryKey: queryKeys.publicWorkspaces,
    queryFn: getPublicWorkspaces,
    staleTime: 30 * 1000,
  });
}

export function fetchWorkspace(queryClient, workspaceId, projectId = null) {
  return queryClient.fetchQuery({
    queryKey: queryKeys.workspace(workspaceId, projectId),
    queryFn: () => getWorkspace(workspaceId, projectId),
    staleTime: 30 * 1000,
  });
}

export function useSaveWorkspace(projectId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ title, layout }) => saveWorkspace({ projectId, title, layout }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.workspaces(projectId) });
    },
  });
}

export function useSaveWorkspaceVersion(projectId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ workspaceId, layout }) => saveWorkspaceVersion(workspaceId, layout),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.workspaces(projectId) });
    },
  });
}

export function useUpdateWorkspace(projectId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ workspaceId, title, is_public, superpublic }) => updateWorkspace(workspaceId, { title, is_public, superpublic }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.workspaces(projectId) });
      queryClient.invalidateQueries({ queryKey: queryKeys.publicWorkspaces });
    },
  });
}

export function useForkWorkspace(projectId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ workspaceId, version }) => forkWorkspace(workspaceId, { projectId, version }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.workspaces(projectId) });
    },
  });
}

export function useDeleteWorkspace(projectId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (workspaceId) => deleteWorkspace(workspaceId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.workspaces(projectId) });
    },
  });
}

// ── Process default queries ────────────────────────────────────────────────────

// Each default embeds its full version list, so selecting a default/version in the UI never
// needs a follow-up fetch (mirrors the workspace hooks above).
export function useProcessDefaults(projectId) {
  return useQuery({
    queryKey: queryKeys.processDefaults(projectId),
    queryFn: () => getProcessDefaults(projectId),
    enabled: !!projectId,
    staleTime: 30 * 1000,
  });
}

export function usePublicProcessDefaults() {
  return useQuery({
    queryKey: queryKeys.publicProcessDefaults,
    queryFn: getPublicProcessDefaults,
    staleTime: 30 * 1000,
  });
}

export function useProcessDefault(defaultId, projectId = null, options = {}) {
  return useQuery({
    queryKey: queryKeys.processDefault(defaultId, projectId),
    queryFn: () => getProcessDefault(defaultId, projectId),
    enabled: !!defaultId && !!projectId,
    staleTime: 30 * 1000,
    ...options,
  });
}

export function useSaveProcessDefault(projectId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body) => saveProcessDefault(projectId, body),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.processDefaults(projectId) });
      queryClient.invalidateQueries({ queryKey: queryKeys.publicProcessDefaults });
    },
  });
}

export function useSaveProcessDefaultVersion(projectId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ defaultId, version }) => saveProcessDefaultVersion(projectId, defaultId, version),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.processDefaults(projectId) });
      queryClient.invalidateQueries({ queryKey: queryKeys.publicProcessDefaults });
      // Also refresh any single-default reads (the "currently-loaded default" lookup) so the
      // latest version is reflected — mirrors how useWorkspace reflects a saved version.
      queryClient.invalidateQueries({ queryKey: ['processDefault'] });
    },
  });
}

// ── Survey system queries ─────────────────────────────────────────────────────

export function useSystems(projectId) {
  return useQuery({
    queryKey: queryKeys.systems(projectId),
    queryFn: () => listSystems(projectId),
    enabled: !!projectId,
    staleTime: 5 * 60 * 1000, // 5 minutes — systems change rarely
  });
}

// NOTE: Does NOT auto-invalidate. Callers invalidate queryKeys.systems(projectId) explicitly.
export function useCreateSystem() {
  return useMutation({
    mutationFn: ({ projectId, name, uploadId }) => createSystem(projectId, { name, uploadId }),
  });
}
