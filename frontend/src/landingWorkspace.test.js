import { describe, expect, it } from 'vitest';
import { landingWorkspace, latestVersion } from './landingWorkspace';

const ws = (id, versions = [1], extra = {}) => ({ id, versions: versions.map(version => ({ version })), ...extra });
const defaultWorkspace = ws('default', [1, 2, 3], { is_public: true, superpublic: true });

describe('latestVersion', () => {
  it('is the last version listed', () => {
    expect(latestVersion(ws('a', [1, 4, 7]))).toBe(7);
  });

  it('is null for a workspace with no versions, or none at all', () => {
    expect(latestVersion(ws('a', []))).toBe(null);
    expect(latestVersion(undefined)).toBe(null);
  });
});

describe('landingWorkspace with a project', () => {
  it("opens the project's first workspace at its latest version", () => {
    const projectWorkspaces = [ws('first', [1, 2]), ws('second', [5])];
    expect(landingWorkspace('p1', { projectWorkspaces, defaultWorkspace })).toEqual({ id: 'first', version: 2 });
  });

  it('opens default when the project has no workspaces', () => {
    expect(landingWorkspace('p1', { projectWorkspaces: [], defaultWorkspace })).toEqual({ id: 'default', version: 3 });
  });

  it('ignores the public workspaces', () => {
    const publicWorkspaces = [ws('gallery', [9], { superpublic: true })];
    expect(landingWorkspace('p1', { projectWorkspaces: [], publicWorkspaces, defaultWorkspace })).toEqual({ id: 'default', version: 3 });
  });

  it('is null while default has not loaded and the project has no workspaces', () => {
    expect(landingWorkspace('p1', { projectWorkspaces: [] })).toBe(null);
  });
});

describe('landingWorkspace without a project', () => {
  it('opens the superpublic workspace first', () => {
    const publicWorkspaces = [ws('pub', [1]), ws('super', [4], { superpublic: true })];
    expect(landingWorkspace(null, { publicWorkspaces, defaultWorkspace })).toEqual({ id: 'super', version: 4 });
  });

  it('opens the first public workspace when none is superpublic', () => {
    const publicWorkspaces = [ws('pub', [2]), ws('other', [1])];
    expect(landingWorkspace(null, { publicWorkspaces, defaultWorkspace })).toEqual({ id: 'pub', version: 2 });
  });

  it('opens default when there are no public workspaces', () => {
    expect(landingWorkspace(null, { publicWorkspaces: [], defaultWorkspace })).toEqual({ id: 'default', version: 3 });
  });

  it('ignores the project workspaces', () => {
    const projectWorkspaces = [ws('mine', [1])];
    expect(landingWorkspace(null, { projectWorkspaces, publicWorkspaces: [], defaultWorkspace })).toEqual({ id: 'default', version: 3 });
  });
});
