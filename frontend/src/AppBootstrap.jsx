import { useContext, useEffect, useRef } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { ProcessContext, buildUrlPath } from './ProcessContext';
import { useWorkspace, useWorkspaces, usePublicWorkspaces } from './datamodel/useQueries';
import { landingWorkspace } from './landingWorkspace';

// On landing at /app (or any URL missing a /w/ segment) while signed in, write a workspace —
// and, when the user has projects, a project — into the URL in a single atomic navigation, so
// the selectors are never stranded at *None*.
//
//   • user has ≥1 project → first project + that project's first workspace (else `default`)
//     → /app/w/<ws>/wv/<v>/p/<project0>
//   • user has no projects → first public/superpublic workspace (`default`)
//     → /app/w/<ws>/wv/<v>
//
// The choice itself is landingWorkspace(), which setCurrentProject also uses when a project
// switch cannot keep the open workspace.
//
// Renders null — a behavior-only sibling of <AutoCreateProjectDialog /> / <AutoOpenProcessEditor />.
function AppBootstrap() {
  const { projects, projectsLoading, currentProject, selectedEnvironment } = useContext(ProcessContext);
  const navigate = useNavigate();
  const location = useLocation();

  // Only the user's own projects auto-select — super-public publications (read_only) are
  // merged into `projects` but shouldn't be picked as the landing project.
  const targetProjectId = currentProject ?? projects.find(p => !p.read_only)?.id ?? null;
  const { data: projectWorkspaces = [], isLoading: pwLoading } = useWorkspaces(targetProjectId);
  const { data: defaultWorkspace } = useWorkspace('default');
  const { data: publicWorkspaces = [], isLoading: pubLoading } = usePublicWorkspaces();

  // Guard so we navigate at most once per needed bootstrap; the guard is only really needed to
  // avoid re-running while React re-renders before the navigation lands, since once the URL has
  // a workspace `selectedEnvironment` is truthy and the early return below stops us anyway.
  const navigatedRef = useRef(false);

  useEffect(() => {
    if (!location.pathname.startsWith('/app')) return;
    if (selectedEnvironment) return;   // workspace already in URL — nothing to bootstrap
    if (projectsLoading) return;       // wait for the project list
    if (navigatedRef.current) return;

    // Wait for the list the choice is made from: that project's workspaces, or the public ones.
    if (targetProjectId ? pwLoading : pubLoading) return;
    const ws = landingWorkspace(targetProjectId, { projectWorkspaces, publicWorkspaces, defaultWorkspace });
    if (!ws) return;                   // default not loaded yet — wait, don't guess
    navigatedRef.current = true;
    navigate(buildUrlPath(ws.id, ws.version, targetProjectId, null, null, null, null));
    // → /app/w/<ws>/wv/<v>/p/<project>, or /app/w/<ws>/wv/<v> with no project (single atomic navigation)
  }, [
    location.pathname, selectedEnvironment, projectsLoading, targetProjectId,
    pwLoading, projectWorkspaces, defaultWorkspace,
    pubLoading, publicWorkspaces, navigate,
  ]);

  return null;
}

export default AppBootstrap;
