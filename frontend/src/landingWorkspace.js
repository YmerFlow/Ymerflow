// Which workspace the app opens when the URL names none. Shared by AppBootstrap (landing at
// /app) and ProcessContext's setCurrentProject (switching project away from a workspace the
// new project cannot open), so the two always make the same choice.

// Latest version number of a workspace (or null if it has none).
export const latestVersion = (ws) => ws?.versions?.[ws.versions.length - 1]?.version ?? null;

// The workspace to open, as { id, version }:
//   • with a project → that project's first workspace, else `default`
//   • without one    → the superpublic workspace, else the first public one, else `default`
// Null while the workspace it needs has not loaded yet.
export function landingWorkspace(projectId, { projectWorkspaces = [], publicWorkspaces = [], defaultWorkspace = null }) {
  const ws = projectId
    ? projectWorkspaces[0] ?? defaultWorkspace
    : publicWorkspaces.find(w => w.superpublic) ?? publicWorkspaces[0] ?? defaultWorkspace;
  return ws ? { id: ws.id, version: latestVersion(ws) } : null;
}
